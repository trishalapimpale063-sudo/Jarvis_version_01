"""
QUANTUM data-science specialist for JARVIS (drop-in plugin).

QUANTUM lives in its own folder and Python environment (default <ecosystem>\\Agents\\QUANTUM, beside the
Jarvis_Upgraded folder). This plugin calls it
through its protocol-1.0 entry point in a separate process:

    <QUANTUM>\\.venv\\Scripts\\python.exe -m quantum --request -     (request JSON on stdin, result JSON on stdout)

so JARVIS needs no new packages (QUANTUM uses pandas, SciPy and scikit-learn) and a QUANTUM failure
cannot take JARVIS down. Every figure QUANTUM reports is computed by deterministic code; no language
model is involved in this integration. Analysis is read-only: the data file is read, never changed.

Settings (JARVIS settings tab -> "QUANTUM data analysis"):
    quantum_dir     where QUANTUM is installed
    allow_training  let QUANTUM train predictive models when a question asks for prediction
    report_dir      where full reports (Markdown + JSON) are saved
    max_seconds     upper bound for one analysis, including any training
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

# Installed as <ecosystem>\Jarvis_Upgraded\plugins\quantum_analysis.py; QUANTUM sits in <ecosystem>\Agents\QUANTUM.
# The old default D:\QUANTUM stopped existing when the projects moved into one folder (4 Dec 2026).
_QUANTUM_DIR = Path(__file__).resolve().parents[2] / "Agents" / "QUANTUM"

PLUGIN = {
    "name": "quantum_analysis",
    "description": (
        "QUANTUM, the data-science specialist. Use it to ANALYSE THE CONTENTS of a data file "
        "(CSV, TSV, Excel .xlsx, JSON, JSON Lines or SQLite): summaries, averages, totals, counts, distributions, "
        "data-quality checks (missing values, duplicates, invalid entries), correlations, statistical tests "
        "(is there a significant difference between groups), regression, predicting a column / training a model, "
        "forecasting a time series, finding anomalies or clusters. Also answers questions about statistics, "
        "machine learning and experiment design without a file. Pass the user's question and the full file path. "
        "Do NOT use it to find or open files (use search_files / open_found_file first to get the path), "
        "for web searches, or for spreadsheet editing."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "question": {"type": "STRING", "description": "The user's analytical question, in their words."},
            "file_path": {"type": "STRING", "description": "Full path of the data file to analyse. Omit for general statistics or ML questions."},
            "target": {"type": "STRING", "description": "Optional: the column to predict or forecast, if the user named it."},
            "task": {
                "type": "STRING",
                "description": "Optional: explore, quality, statistics, train, forecast, anomaly, cluster or research. Leave empty to let QUANTUM decide.",
            },
        },
        "required": ["question"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": "quantum",
    "title": "QUANTUM data analysis",
    "fields": [
        {"key": "quantum_dir", "label": "QUANTUM folder", "type": "text", "default": str(_QUANTUM_DIR)},
        {"key": "allow_training", "label": "Allow model training", "type": "toggle", "default": True},
        {"key": "report_dir", "label": "Report folder", "type": "text", "default": str(_QUANTUM_DIR / ".quantum" / "jarvis-reports")},
        {"key": "max_seconds", "label": "Time limit per analysis (seconds)", "type": "text", "default": "110"},
    ],
}

TASKS = {"explore", "quality", "statistics", "train", "forecast", "anomaly", "cluster", "research"}
SKIP_PREFIXES = ("[Calculated] Loaded ", "[Analysis] Methods applied", "[Synthetic data]")
PRIORITY = ("[Reliability warning]", "[Model evaluation]", "[Statistical evidence]", "[Correlation, not causation]", "[Forecast]",
            "[Statistical anomaly]", "[Data quality]", "[Measured]", "[Recommendation]", "[Untrusted content]", "[Analysis]", "[Calculated]")


def _settings() -> dict:
    defaults = {f["key"]: f["default"] for f in PLUGIN_SETTINGS["fields"]}
    try:
        from memory.config_manager import get_plugin_config
        stored = get_plugin_config(PLUGIN_SETTINGS["namespace"])
    except Exception:
        stored = {}
    return {**defaults, **{k: v for k, v in stored.items() if v not in (None, "")}}


def _seconds(value, default: float = 110.0) -> float:
    try:
        return max(20.0, min(600.0, float(value)))
    except (TypeError, ValueError):
        return default


def _say(finding: str, limit: int = 260) -> str:
    """'[Label] text' -> 'Label: text', shortened at a sentence boundary for speech."""
    m = re.match(r"^\[([^\]]+)\]\s*(.*)$", finding, re.S)
    text = f"{m.group(1)}: {m.group(2)}" if m else finding
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("; "))
    return (cut[: stop + 1] if stop > limit // 2 else cut.rstrip() + "…").strip()


def _key_findings(result: dict, n: int, question: str = "") -> list[str]:
    """Findings most relevant to the question first (shared words), then by evidence type."""
    found = [f["text"] for f in result.get("findings", []) if not f["text"].startswith(SKIP_PREFIXES)]
    words = {w for w in re.findall(r"[a-z_]{4,}", question.lower())}
    rank = {p: i for i, p in enumerate(PRIORITY)}

    def key(text: str):
        overlap = len(words & set(re.findall(r"[a-z_]{4,}", text.lower())))
        return (-overlap, next((rank[p] for p in PRIORITY if text.startswith(p)), len(PRIORITY)))

    found.sort(key=key)
    return found[:n]


def _save(report_dir: Path, question: str, result: dict) -> Path | None:
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", question.lower()).strip("-")[:50] or "analysis"
        base = report_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
        md = next((c["inputs"].get("markdown") for c in result.get("calculations", []) if c["name"] == "report_markdown"), None)
        base.with_suffix(".json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        if md:
            base.with_suffix(".md").write_text(md, encoding="utf-8")
            return base.with_suffix(".md")
        return base.with_suffix(".json")
    except OSError:
        return None


def build_request(question: str, file_name: str | None, target: str, task: str, deadline: float) -> dict:
    context: dict = {"report": True}
    if file_name:
        context["dataset"] = file_name
    if target:
        context["target"] = target
    if task in TASKS:
        context["mode"] = task
    return {
        "protocol_version": "1.0", "task_id": f"jarvis-{uuid.uuid4().hex[:12]}", "agent_id": "quantum",
        "query": question[:8000], "objective": question[:8000], "context": context, "constraints": ["no_model"],
        "deadline_seconds": deadline, "max_model_calls": 0, "max_output_tokens": 0,
        # every QUANTUM tool; the host grants below still decide what may actually run
        "allowed_tools": [],
    }


def call_quantum(request: dict, quantum_dir: Path, data_path: Path | None, allow_training: bool, limit: float) -> dict:
    python = quantum_dir / ".venv" / "Scripts" / "python.exe"
    cmd = [str(python), "-B", "-m", "quantum", "--request", "-", "--max-train-seconds", str(int(limit * 0.75))]
    if data_path is not None:
        cmd += ["--dataset", str(data_path)]
    if allow_training:
        cmd.append("--allow-training")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(cmd, input=json.dumps(request), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          cwd=str(quantum_dir), env=env, timeout=limit + 15, creationflags=flags)
    if proc.returncode != 0 or not proc.stdout.strip().startswith("{"):
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise RuntimeError(f"QUANTUM exited with code {proc.returncode}: {tail[0][:200]}")
    return json.loads(proc.stdout)


def run(parameters: dict, player=None, session_memory=None) -> str:
    question = str(parameters.get("question") or "").strip()
    if not question:
        return "Sir, what would you like QUANTUM to analyse?"
    cfg = _settings()
    quantum_dir = Path(str(cfg["quantum_dir"])).expanduser()
    if not (quantum_dir / ".venv" / "Scripts" / "python.exe").is_file():
        return f"Sir, QUANTUM is not installed at {quantum_dir}. Set its folder in the QUANTUM settings."
    data_path = None
    raw_path = str(parameters.get("file_path") or "").strip().strip('"').strip("'")
    if raw_path:
        p = Path(os.path.expandvars(raw_path)).expanduser()
        if not p.is_file():
            return f"Sir, I could not find the data file '{raw_path}'. Shall I search for it first?"
        data_path = p.resolve()
    limit = _seconds(cfg.get("max_seconds"))
    allow_training = bool(cfg.get("allow_training", True))
    request = build_request(question, data_path.name if data_path else None, str(parameters.get("target") or "").strip(),
                            str(parameters.get("task") or "").strip().lower(), max(10.0, limit - 5))
    try:
        request["allowed_tools"] = _allowed_tools(quantum_dir)
    except Exception:
        return "Sir, QUANTUM's tool list could not be read; please check its installation."
    if player:
        try:
            player.write_log(f"JARVIS: QUANTUM is analysing{(' ' + data_path.name) if data_path else ''}…")
        except Exception:
            pass
    try:
        result = call_quantum(request, quantum_dir, data_path, allow_training, limit)
    except subprocess.TimeoutExpired:
        return f"Sir, QUANTUM did not finish within {int(limit)} seconds and was stopped. Try a narrower question or raise its time limit in settings."
    except Exception as e:
        return f"Sir, QUANTUM could not complete the analysis: {e}"
    return _render(question, result, Path(str(cfg["report_dir"])).expanduser(), player)


_TOOLS_CACHE: dict[str, list[str]] = {}


def _allowed_tools(quantum_dir: Path) -> list[str]:
    """QUANTUM's own tool list (read once from its manifest), so the request grants exactly what exists."""
    key = str(quantum_dir)
    if key not in _TOOLS_CACHE:
        manifest = json.loads((quantum_dir / "agent.json").read_text(encoding="utf-8"))
        _TOOLS_CACHE[key] = sorted(manifest["available_tools"])
    return _TOOLS_CACHE[key]


def _render(question: str, result: dict, report_dir: Path, player) -> str:
    status = result.get("status", "failed")
    summary = (result.get("summary") or "").strip()
    saved = _save(report_dir, question, result)
    findings = _key_findings(result, 6, question)
    if player:
        try:
            lines = [f"Status: {status}", "", summary, ""] + [f"• {_say(f, 600)}" for f in findings]
            risks = result.get("risks") or []
            if risks:
                lines += ["", "Risks:"] + [f"• {r[:300]}" for r in risks[:3]]
            lims = [x for x in (result.get("limitations") or []) if not x.startswith("Ignored unrecognised")]
            if lims:
                lines += ["", "Limitations:"] + [f"• {x[:300]}" for x in lims[:4]]
            if saved:
                lines += ["", f"Full report: {saved}"]
            player.show_content(f"QUANTUM — {question[:38]}", "\n".join(lines))
        except Exception:
            pass
    if status == "blocked":
        codes = {e.get("code") for e in result.get("errors", [])}
        messages = " ".join(e.get("message", "") for e in result.get("errors", []))
        if "permission_denied" in codes and "model_training" in messages:
            return ("Sir, answering that needs a predictive model, and model training is switched off. "
                    "Turn on 'Allow model training' in the QUANTUM section of my settings, then ask again.")
        if "resource_budget" in codes:
            return f"Sir, that analysis is larger than QUANTUM's safety limits allow, so it did not start. {summary.replace('Blocked: ', '')[:300]}"
        if codes & {"unsafe_format", "unsupported_format"}:
            return f"Sir, QUANTUM will not open that file type: {summary.replace('Blocked: ', '')[:300]}"
        return f"Sir, QUANTUM stopped: {summary.replace('Blocked: ', '')[:400]}"
    if status == "needs_clarification":
        ask = next((s["objective"] for s in result.get("suggested_next_steps", []) if s["type"] == "clarification_question"), "")
        return f"Sir, QUANTUM needs more detail: {summary[:250]} {ask[:300]}".strip()
    if status in ("failed", "cancelled"):
        return f"Sir, the analysis did not complete ({status}): {summary[:300]}"
    # QUANTUM's summary leads with the direct answer; supporting findings go to the on-screen panel.
    answer = summary[:800] if summary else (_say(findings[0], 400) if findings else "the analysis finished without findings.")
    tail = f" The full report is on screen and saved as {saved.name}." if saved else " The details are on screen."
    if status == "partial":
        tail = " Part of the analysis could not run; see the report." + tail
    return f"Sir, {answer}{tail}"
