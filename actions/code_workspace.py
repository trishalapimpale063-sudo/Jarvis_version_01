"""
actions/code_workspace.py — work on a codebase that already exists.

dev_agent builds new projects. This inspects and changes existing ones, in a fixed order:
inspect → plan → back up → modify → run tests → analyse → verify → report.

An edit must match exactly once, a copy of each file is kept first, and if the tests get worse the edit is taken back.
Tests are the project's own code, so running them needs a click the first time for each project.
Nothing here installs packages.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from core import confirm

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "env", "dist", "build", ".pytest_cache", ".mypy_cache", "backups", ".jarvis_backups", ".idea", ".vs"}
_TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".toml", ".yaml", ".yml", ".md", ".txt", ".html", ".css", ".java", ".c", ".cpp", ".h", ".cs", ".go", ".rs", ".ps1", ".bat", ".sh", ".ini", ".cfg"}
_MAX_FILE = 1_500_000
_authorized: set[str] = set()
_lock = threading.Lock()
_ENTRY_HINTS = ("main.py", "app.py", "manage.py", "index.js", "server.js", "src/main.py", "src/index.ts")
_DEP_FILES = ("requirements.txt", "pyproject.toml", "setup.py", "package.json", "Pipfile", "go.mod", "Cargo.toml")


def _root(p: str) -> Path | None:
    if not p:
        return None
    r = Path(p).expanduser()
    return r.resolve() if r.is_dir() else None


def _inside(root: Path, rel: str) -> Path | None:
    """Only a file inside the project. A model-written '..\\..\\Windows' path stops here."""
    try:
        target = (root / rel).resolve()
        target.relative_to(root)
        return target
    except (ValueError, OSError):
        return None


def _walk(root: Path):
    for p in root.rglob("*"):
        if p.is_file() and not (set(p.relative_to(root).parts[:-1]) & _SKIP_DIRS) and p.suffix.lower() in _TEXT_EXT:
            yield p


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace") if p.stat().st_size <= _MAX_FILE else ""
    except OSError:
        return ""


def inspect_project(root: Path) -> str:
    counts: dict[str, int] = {}
    tops: dict[str, int] = {}
    total = 0
    for p in _walk(root):
        total += 1
        counts[p.suffix.lower()] = counts.get(p.suffix.lower(), 0) + 1
        parts = p.relative_to(root).parts
        tops[parts[0] if len(parts) > 1 else "."] = tops.get(parts[0] if len(parts) > 1 else ".", 0) + 1
    deps = [d for d in _DEP_FILES if (root / d).exists()]
    entry = [e for e in _ENTRY_HINTS if (root / e).exists()]
    tests = sorted(str(p.relative_to(root)) for p in _walk(root) if re.match(r"(test_.*|.*_test|.*\.test)\.", p.name))[:12]
    return (f"Project: {root}\nFiles: {total} ({', '.join(f'{k} {v}' for k, v in sorted(counts.items(), key=lambda x: -x[1])[:6])})\n"
            f"Folders: {', '.join(f'{k} ({v})' for k, v in sorted(tops.items(), key=lambda x: -x[1])[:10])}\n"
            f"Entry points: {', '.join(entry) or 'none found'}\nDependency files: {', '.join(deps) or 'none'}\nTests: {', '.join(tests) or 'none found'}")


def dependencies(root: Path) -> str:
    out = []
    req = root / "requirements.txt"
    if req.exists():
        out.append("requirements.txt: " + ", ".join(ln.strip() for ln in _read(req).splitlines() if ln.strip() and not ln.startswith("#"))[:1500])
    pkg = root / "package.json"
    if pkg.exists():
        try:
            d = json.loads(_read(pkg))
            out.append("package.json: " + ", ".join(list(d.get("dependencies", {})) + list(d.get("devDependencies", {})))[:1500])
        except ValueError:
            out.append("package.json could not be read")
    pp = root / "pyproject.toml"
    if pp.exists():
        out.append("pyproject.toml is present")
    return "\n".join(out) or "No dependency files found."


def search_symbol(root: Path, symbol: str, limit: int = 40) -> str:
    if not symbol:
        return "Please specify the symbol to search for."
    defn = re.compile(rf"^\s*(?:async\s+def|def|class|function|const|let|var|interface|type)\s+{re.escape(symbol)}\b")
    word = re.compile(rf"\b{re.escape(symbol)}\b")
    defs, refs = [], []
    for p in _walk(root):
        for n, line in enumerate(_read(p).splitlines(), 1):
            if word.search(line):
                row = f"{p.relative_to(root)}:{n}: {line.strip()[:120]}"
                (defs if defn.search(line) else refs).append(row)
    if not defs and not refs:
        return f"'{symbol}' not found in this project."
    return (f"Defined at:\n" + ("\n".join(defs[:10]) or "(no definition found)") + f"\n\nUsed at ({len(refs)}):\n" + "\n".join(refs[:limit]))


_TRACE_PY = re.compile(r'File "([^"]+)", line (\d+)(?:, in (\S+))?')
_ERR_LINE = re.compile(r"^(\w*(?:Error|Exception|Warning|Interrupt)\b.*)$", re.M)


def diagnose(root: Path, text: str) -> str:
    """Read a traceback or error log: what failed and where in this project."""
    if not text.strip():
        return "Please provide the error text or a log file."
    frames = _TRACE_PY.findall(text)
    errors = _ERR_LINE.findall(text)
    mine = []
    for f, line, fn in frames:
        try:
            rel = Path(f).resolve().relative_to(root)
        except (ValueError, OSError):
            rel = None
            cand = root / f
            if cand.exists():
                rel = Path(f)
        if rel is not None:
            mine.append((str(rel), int(line), fn))
    if not frames and not errors:
        return "I could not find a Python traceback or a named error in that text."
    out = [f"Error: {errors[-1]}" if errors else "Error: not named in the text"]
    if mine:
        f, n, fn = mine[-1]
        out.append(f"Deepest frame in this project: {f}:{n}" + (f" in {fn}" if fn else ""))
        src = _read(root / f).splitlines()
        if 0 < n <= len(src):
            out.append("Code around it:\n" + "\n".join(f"{i}: {src[i - 1]}" for i in range(max(1, n - 3), min(len(src), n + 2) + 1)))
    else:
        out.append("No frame in this project: the failure is in a library or the environment.")
    return "\n".join(out)


def _test_command(root: Path, requested: str) -> list[str] | None:
    """Only recognised test runners, run without a shell."""
    r = (requested or "").strip()
    if not r:
        if (root / "package.json").exists() and not any(root.glob("test*")) and "test" in _read(root / "package.json"):
            return ["npm", "test"]
        return [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
    parts = r.split()
    head = parts[0].lower()
    if head in ("pytest", "py.test"):
        return [sys.executable, "-m", "pytest", *parts[1:]]
    if head in ("python", "py") and parts[1:3] in (["-m", "pytest"], ["-m", "unittest"]):
        return [sys.executable, *parts[1:]]
    if head == "npm" and parts[1:2] == ["test"]:
        return parts
    return None


_SUMMARY = re.compile(r"(\d+) (passed|failed|errors?)\b")


def run_tests(root: Path, requested: str = "", timeout: int = 180) -> dict:
    cmd = _test_command(root, requested)
    if cmd is None:
        return {"ok": False, "ran": False, "text": f"I only run recognised test commands (pytest, python -m unittest, npm test), not '{requested}'."}
    key = str(root).lower()
    with _lock:
        known = key in _authorized
    if not known:
        if not confirm.ask_and_wait(f"run_tests:{key}", f"Run the tests in {root.name}?", f"This runs the project's own code on this computer.\nFolder: {root}\nCommand: {' '.join(cmd[-4:])}"):
            return {"ok": False, "ran": False, "text": "The tests were not run because nobody allowed it."}
        with _lock:
            _authorized.add(key)
    try:
        with tempfile.TemporaryDirectory(prefix="jarvis-test-cache-") as cache:
            env = None
            if cmd[0] == sys.executable:
                # A same-size edit within one second can match an old timestamp-based .pyc.
                env = {**os.environ, "PYTHONPYCACHEPREFIX": cache, "PYTHONDONTWRITEBYTECODE": "1"}
            elif cmd[0] == "npm":
                cmd = [shutil.which("npm") or "npm", *cmd[1:]]
            r = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "ran": True, "text": f"The tests did not finish within {timeout} seconds."}
    except FileNotFoundError as e:
        return {"ok": False, "ran": False, "text": f"Test runner not found: {e}"}
    out = (r.stdout + "\n" + r.stderr).strip()
    if "No module named pytest" in out:
        return {"ok": False, "ran": False, "text": "pytest is not installed for this Python, so the tests could not run. I will not install it without being asked."}
    tally = {"passed": 0, "failed": 0, "errors": 0}
    for n, kind in _SUMMARY.findall(out[-1500:]):
        tally["errors" if kind.startswith("error") else kind] = int(n)
    if r.returncode == 5 and "no tests ran" in out.lower():
        return {"ok": False, "ran": True, "tally": tally, "text": "No tests were found, so this proves nothing."}
    return {"ok": r.returncode == 0, "ran": True, "tally": tally, "code": r.returncode, "text": out[-3000:]}


def _backup(root: Path, files: list[Path]) -> Path:
    dest = root / ".jarvis_backups" / time.strftime("%Y%m%d-%H%M%S")
    n = 0
    while dest.exists():
        n += 1
        dest = dest.with_name(f"{dest.name.split('_')[0]}_{n}")
    for f in files:
        t = dest / f.relative_to(root)
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, t)
    return dest


def _restore(root: Path, backup: Path, created: list[Path]) -> None:
    for f in backup.rglob("*"):
        if f.is_file():
            shutil.copy2(f, root / f.relative_to(backup))
    for c in created:
        c.unlink(missing_ok=True)


def apply_edit(root: Path, edits: list[dict], test: str = "", verify: bool = True) -> str:
    """Back up → modify → test → keep the change only if nothing got worse."""
    if not edits:
        return "No changes were given."
    planned, created = [], []
    for e in edits:
        rel = str(e.get("path") or "")
        target = _inside(root, rel)
        if target is None:
            return f"Refused: '{rel}' is outside the project. Nothing was changed."
        old, new = e.get("old"), e.get("new", "")
        if old in (None, ""):
            if target.exists():
                return f"Refused: {rel} already exists and no text to replace was given. Nothing was changed."
            planned.append((target, None, new))
            continue
        if not target.is_file():
            return f"Refused: {rel} not found. Nothing was changed."
        src = target.read_text(encoding="utf-8")
        n = src.count(old)
        if n != 1:
            return f"Refused: the text to replace appears {n} times in {rel}, and it must appear exactly once. Nothing was changed."
        planned.append((target, src.replace(old, new), None))

    before = run_tests(root, test) if verify else {"ran": False}
    if verify and not before.get("ran"):
        return f"I did not change anything: {before['text']}"
    backup = _backup(root, [t for t, s, _n in planned if s is not None])
    for target, changed, fresh in planned:
        if changed is not None:
            target.write_text(changed, encoding="utf-8")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(fresh, encoding="utf-8")
            created.append(target)
    names = ", ".join(str(t.relative_to(root)) for t, _s, _n in planned)
    if not verify:
        return f"NOT VERIFIED: changed {names} without running tests. Backup: {backup}"
    after = run_tests(root, test)
    b, a = before.get("tally", {}), after.get("tally", {})
    worse = (after.get("code") != 0 and before.get("code") == 0) or a.get("failed", 0) + a.get("errors", 0) > b.get("failed", 0) + b.get("errors", 0) or a.get("passed", 0) < b.get("passed", 0)
    if worse:
        _restore(root, backup, created)
        return f"Could not keep the change: the tests got worse, so {names} was put back. Before: {b}. After: {a}.\n{after['text'][-1200:]}"
    state = "All tests pass." if after["ok"] else f"Tests still fail as they did before: {a}."
    return f"Changed {names}. Before: {b}. After: {a}. {state} Backup: {backup}"


def rollback(root: Path) -> str:
    base = root / ".jarvis_backups"
    runs = sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime) if base.exists() else []
    if not runs:
        return "There is no backup to restore in this project."
    _restore(root, runs[-1], [])
    names = [str(f.relative_to(runs[-1])) for f in runs[-1].rglob("*") if f.is_file()]
    return f"Restored {', '.join(names)} from the backup taken at {runs[-1].name}."


def code_workspace(parameters: dict = None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    action = str(p.get("action") or "").lower().strip()
    root = _root(str(p.get("project") or ""))
    if root is None:
        return "Please specify the project folder: that path was not found."
    if player:
        player.write_log(f"[Code] {action} in {root.name}")
    if action == "inspect":
        return inspect_project(root)
    if action == "dependencies":
        return dependencies(root)
    if action in ("search", "search_symbol", "references"):
        return search_symbol(root, str(p.get("symbol") or p.get("query") or ""))
    if action == "read_file":
        target = _inside(root, str(p.get("path") or ""))
        return (_read(target)[:6000] or "That file is empty or too large.") if target and target.is_file() else "That file was not found in the project."
    if action == "diagnose":
        text = str(p.get("text") or "")
        if not text and p.get("path"):
            target = _inside(root, str(p["path"]))
            text = _read(target)[-20000:] if target and target.is_file() else ""
        return diagnose(root, text)
    if action == "run_tests":
        r = run_tests(root, str(p.get("test") or ""))
        if not r.get("ran"):
            return f"Could not run the tests: {r['text']}"
        return ("Tests passed. " if r["ok"] else "Tests failed. ") + f"{r.get('tally')}\n{r['text'][-2500:]}"
    if action == "apply_edit":
        edits = p.get("edits")
        if not edits and p.get("path"):
            edits = [{"path": p["path"], "old": p.get("old"), "new": p.get("new", "")}]
        return apply_edit(root, edits or [], str(p.get("test") or ""), verify=p.get("verify", True) is not False)
    if action == "rollback":
        return rollback(root)
    return "Please specify action: inspect, dependencies, search_symbol, read_file, diagnose, run_tests, apply_edit or rollback."


TOOL = {
    "name": "code_workspace",
    "description": ("Works on an EXISTING codebase: inspect its structure and dependencies, find a symbol and its references, read a file, diagnose a traceback, "
                    "run its tests, apply an edit (backed up, tested, taken back if tests get worse), roll back. Use dev_agent only to build a new project."),
    "parameters": {"type": "OBJECT", "properties": {
        "action": {"type": "STRING", "description": "inspect | dependencies | search_symbol | read_file | diagnose | run_tests | apply_edit | rollback"},
        "project": {"type": "STRING", "description": "Full path of the project folder"},
        "symbol": {"type": "STRING", "description": "search_symbol: a function, class or variable name"},
        "path": {"type": "STRING", "description": "A file, relative to the project"},
        "text": {"type": "STRING", "description": "diagnose: the error text"},
        "old": {"type": "STRING", "description": "apply_edit: exact text to replace, which must appear exactly once"},
        "new": {"type": "STRING", "description": "apply_edit: replacement text"},
        "test": {"type": "STRING", "description": "Test command: pytest ..., python -m unittest ..., or npm test"},
    }, "required": ["action", "project"]},
    "handler": code_workspace,
}
