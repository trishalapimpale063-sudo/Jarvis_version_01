"""Run tests in a disposable source copy; never touch live credentials or history."""
from pathlib import Path
import atexit
import os
import site
import sys
import shutil
import tempfile
import time
import subprocess

ROOT = Path(__file__).resolve().parent.parent
os.environ["JARVIS_TEST_AGENT_ROOT"] = str(ROOT.parent / "Agents")
sys.path.insert(0, str(ROOT))
deps = ROOT / ".test-deps"
if deps.is_dir():
    site.addsitedir(str(deps))
    sys.path.remove(str(deps))
    sys.path.insert(0, str(deps))
    os.environ["PYTHONPATH"] = os.pathsep.join([str(deps), str(ROOT), os.environ.get("PYTHONPATH", "")])

def prepare_workspace():
    artifacts = ROOT / "reports" / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    # A test that leaves a process holding its workspace open can leave an empty folder behind at exit; tidy
    # those from earlier runs. rmdir only removes EMPTY folders, and the age check skips a run that is starting.
    for old in artifacts.glob("test-workspace-*"):
        try:
            if old.is_dir() and time.time() - old.stat().st_mtime > 600:
                old.rmdir()
        except OSError:
            pass
    sandbox = Path(tempfile.mkdtemp(prefix="test-workspace-", dir=artifacts))
    # Copy application sources and test fixtures, never account data or history.
    for folder in ("core", "actions", "integrations", "memory", "dashboard", "anywhere", "ultimate", "plugins", "tools", "tests"):
        for src in (ROOT / folder).rglob("*"):
            if src.is_file() and "__pycache__" not in src.parts and "prime-projects" not in src.parts and (
                src.suffix in (".py", ".txt", ".html", ".css", ".js", ".webmanifest", ".svg", ".png")
                or (folder == "tests" and "fixtures" in src.parts)):
                dst = sandbox / src.relative_to(ROOT)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    for src in [*ROOT.glob("*.py"), *ROOT.glob("*.bat"), ROOT / ".gitignore", ROOT / "requirements.txt"]:
        shutil.copy2(src, sandbox / src.name)
    (sandbox / "config").mkdir()
    (sandbox / ".jarvis-test-workspace").write_text("isolated test data only", encoding="utf-8")
    # Give headless UI tests a completed setup without any real account keys.
    (sandbox / "config" / "api_keys.json").write_text(
        '{"gemini_api_key":"test-placeholder","os_system":"windows","keys_setup_done":true,'
        '"brain_priority":["openai","gemini","deepseek"]}', encoding="utf-8")
    sys.path.insert(0, str(sandbox))
    os.chdir(sandbox)
    print(f"Isolated test workspace: {sandbox}", flush=True)
    return sandbox

if __name__ == "__main__":
    args = sys.argv[1:]
    if "--isolated" in args:
        args.remove("--isolated")
    if "--per-file" in args:
        args.remove("--per-file")
        results = []
        logdir = ROOT / "reports" / "test-modules-20261117"
        logdir.mkdir(parents=True, exist_ok=True)
        for test in sorted((ROOT / "tests").glob("test_*.py")):
            print(f"Checking {test.name} ...", flush=True)
            with (logdir / f"{test.stem}.txt").open("w", encoding="utf-8") as log:
                try:
                    result = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                        f"tests/{test.name}", "-q", "-ra", "--tb=short", "-o", "faulthandler_timeout=45", *args],
                        stdout=log, stderr=subprocess.STDOUT, timeout=180)
                    code = result.returncode
                except subprocess.TimeoutExpired:
                    code = 124
            tail = (logdir / f"{test.stem}.txt").read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
            print("\n".join(tail), flush=True)
            results.append((test.name, code))
        print(f"Modules: {len(results)}, passed: {sum(code == 0 for _, code in results)}, failed: {[n for n,c in results if c]}", flush=True)
        raise SystemExit(int(any(c for _, c in results)))
    sandbox = prepare_workspace()
    if not any(arg.startswith("--basetemp") for arg in args):
        args += ["--basetemp", str(sandbox / "test-temp")]
    browser_dir = ROOT / "reports" / "artifacts" / "test-browsers"
    if not browser_dir.is_dir():
        # A private browser copy is optional: Playwright's own store holds the same builds.
        browser_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    if browser_dir.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browser_dir))
    # Each run copies the app (about 20 MB); remove it so reports/artifacts does not grow without limit.
    # Set JARVIS_KEEP_TEST_WORKSPACE=1 to keep it for inspecting a failure. Registered as an exit hook BEFORE
    # pytest loads tests/conftest.py: hooks run last-registered-first, so conftest's own exit hook (which puts
    # the workspace's config/memory files back) finishes before the folder is removed.
    def _remove_workspace():
        if os.environ.get("JARVIS_KEEP_TEST_WORKSPACE"):
            return
        os.chdir(ROOT)
        shutil.rmtree(sandbox, ignore_errors=True)
        if sandbox.exists():
            print(f"Could not fully remove test workspace (a file is still in use): {sandbox}", flush=True)
    atexit.register(_remove_workspace)
    import pytest
    raise SystemExit(pytest.main(args or ["tests", "-q"]))
