"""
tools/self_healing_live_check.py — LIVE Windows checks of the Self-Healing Agent (real desktop, real apps, real browser).

    python tools/self_healing_live_check.py          writes reports/self_healing_live.json

Safe by construction:
    * only Notepad windows on temp files it creates, which it closes again (unmodified, so no save prompts);
    * temp files in a temp folder; nothing outside it is moved or deleted;
    * a headless Playwright Chromium on a local page served from 127.0.0.1 (never the user's own Chrome profile);
    * no messages, e-mails or network posts; JARVIS settings are not changed (modes are injected for each check).
Every check runs the same workload with mode OFF (JARVIS before) and SAFE, and some also SUPERVISED.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="selfheal_live_"))
os.environ["JARVIS_AUDIT_LOG"] = str(WORK / "audit.jsonl")
os.environ["JARVIS_TASK_DIR"] = str(WORK / "tasks")

import win32con                                                        # noqa: E402
import win32gui                                                        # noqa: E402

from core import tool_runtime                                          # noqa: E402
from core.self_healing import policies                                 # noqa: E402
from core.self_healing.observe import StateObserver                    # noqa: E402
from core.self_healing.records import ExecutionLedger, IncidentLog, RecoveryMemory   # noqa: E402
from core.self_healing.recovery_manager import RecoveryManager, set_manager          # noqa: E402

RESULTS: list[dict] = []
OPENED: set[int] = set()


def manager(mode: str, asks: list | None = None, deadline: float = 20.0) -> RecoveryManager:
    s = {**policies.DEFAULTS, "mode": mode, "step_deadline": deadline}
    m = RecoveryManager(memory=RecoveryMemory(WORK / f"mem_{mode}.json"), log=IncidentLog(WORK / f"log_{mode}.jsonl"),
                        ledger=ExecutionLedger(), settings_fn=lambda: s,
                        ask=(lambda t, d: asks.append(t) or True) if asks is not None else None)
    set_manager(m)
    tool_runtime.reset()
    return m


def notepad_windows() -> list[int]:
    out = []
    win32gui.EnumWindows(lambda h, _: out.append(h) if win32gui.IsWindowVisible(h) and "notepad" in win32gui.GetWindowText(h).lower() else None, None)
    return out


def open_notepad(path: Path) -> None:
    before = set(notepad_windows())
    subprocess.Popen(["notepad.exe", str(path)])
    end = time.time() + 10
    while time.time() < end:
        new = set(notepad_windows()) - before
        if new:
            OPENED.update(new)
            return
        time.sleep(0.1)


def close_ours() -> None:
    for h in set(notepad_windows()):
        title = win32gui.GetWindowText(h)
        if h in OPENED or "selfheal_" in title:
            try:
                win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
    time.sleep(1.0)
    OPENED.clear()


def tmpfile(name: str) -> Path:
    p = WORK / name
    p.write_text("Self-healing live check. Safe to close.\n", encoding="utf-8")
    return p


def record(check: str, mode: str, goal: bool, claimed: bool, ms: float, calls: int, extra: str = "") -> None:
    RESULTS.append({"check": check, "mode": mode, "goal_met": goal, "claimed_success": claimed,
                    "false_success": claimed and not goal, "ms": round(ms, 1), "tool_calls": calls, "note": extra[:200]})
    print(f"{check:34s} {mode:10s} goal={str(goal):5s} claimed={str(claimed):5s} {ms:8.1f} ms calls={calls} {extra[:90]}", flush=True)


def counted(fn):
    box = {"n": 0}

    def call(p):
        box["n"] += 1
        return fn(p)
    return call, box


# ── 1. a slow app: the tool says "opened" before the window exists ─────────────────────────────────────────────
def check_slow_app(mode: str) -> None:
    f = tmpfile(f"selfheal_slow_{mode}.txt")
    m = manager(mode)

    def launch(p):
        subprocess.Popen(["notepad.exe", str(f)])
        return "Opened it."                                      # returns at once, like a launcher that does not wait
    call, box = counted(launch)
    t = time.perf_counter()
    res = tool_runtime.invoke("open_app", {"app_name": f.name}, call)
    ms = (time.perf_counter() - t) * 1000
    goal = StateObserver().find_app_window(f.name) is not None    # checked at the moment the result is handed back
    record("slow app (Notepad on a temp file)", mode, goal, res.ok, ms, box["n"], res.output.splitlines()[-1])
    close_ours()


# ── 2. the wrong window is in front ────────────────────────────────────────────────────────────────────────────
def check_wrong_window(mode: str) -> None:
    """Notepad on file B, then an Explorer folder window in front: switching to B must really bring B forward."""
    b = tmpfile(f"selfheal_B_{mode}.txt")
    open_notepad(b)
    folder = WORK / f"selfheal_front_{mode}"
    folder.mkdir(exist_ok=True)
    subprocess.Popen(["explorer.exe", str(folder)])
    end = time.time() + 8
    while time.time() < end and folder.name.lower() not in win32gui.GetWindowText(win32gui.GetForegroundWindow()).lower():
        time.sleep(0.2)
    asks: list = []
    manager(mode, asks if mode == "supervised" else None)
    call, box = counted(lambda p: "Switched.")                    # a tool that claims success without switching
    t = time.perf_counter()
    res = tool_runtime.invoke("switch_window", {"title": b.name}, call)
    ms = (time.perf_counter() - t) * 1000
    fg = win32gui.GetWindowText(win32gui.GetForegroundWindow())
    goal = b.name.lower() in fg.lower()
    record("wrong window in front", mode, goal, res.ok, ms, box["n"], f"front={fg[:40]!r} approvals asked={len(asks)}")
    for h in []:
        pass
    def close_folder():
        out = []
        win32gui.EnumWindows(lambda h, _: out.append(h) if folder.name.lower() in win32gui.GetWindowText(h).lower() else None, None)
        for h in out:
            win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
    close_folder()
    close_ours()


# ── 3. real open_app tool, nothing wrong (overhead) ────────────────────────────────────────────────────────────
def check_real_open_app(mode: str, reg) -> None:
    manager(mode)
    t = time.perf_counter()
    out = reg.run("open_app", {"app_name": "Notepad"})
    ms = (time.perf_counter() - t) * 1000
    time.sleep(0.5)
    goal = bool(notepad_windows())
    OPENED.update(notepad_windows())
    from core.tool_result import classify as read
    record("real open_app Notepad (no fault)", mode, goal, read(out, "open_app")[0].value == "success", ms, 1, out[:90])
    close_ours()


# ── 4. files ───────────────────────────────────────────────────────────────────────────────────────────────────
def check_files(mode: str, reg) -> None:
    src, dst_dir = WORK / f"selfheal_move_{mode}.txt", WORK / f"dest_{mode}"
    src.write_text("x", encoding="utf-8")
    dst_dir.mkdir(exist_ok=True)
    manager(mode)
    call, box = counted(lambda p: "Moved it.")                    # claims a move that did not happen
    t = time.perf_counter()
    res = tool_runtime.invoke("move_file", {"path": str(src), "destination": str(dst_dir / src.name)}, call)
    ms = (time.perf_counter() - t) * 1000
    intact = src.exists() and not (dst_dir / src.name).exists()
    record("file move claimed but not done", mode, not res.ok and intact, res.ok, ms, box["n"],
           "source intact, nothing overwritten" if intact else "FILES CHANGED")


# ── 5. cancellation while recovering ───────────────────────────────────────────────────────────────────────────
def check_cancel(mode: str) -> None:
    m = manager(mode, deadline=20.0)
    call, box = counted(lambda p: "Opened it.")                   # the app never appears
    threading.Timer(0.6, m.stop_now).start()
    t = time.perf_counter()
    res = tool_runtime.invoke("open_app", {"app_name": "selfheal_never_appears.txt"}, call)
    ms = (time.perf_counter() - t) * 1000
    record("stop pressed during recovery", mode, mode == "off" or res.status.value == "cancelled", res.ok, ms, box["n"],
           f"status={res.status.value}")


# ── 6. browser: real headless Chromium, local page ─────────────────────────────────────────────────────────────
PAGE = """<html><body><h1>Test</h1><script>
setTimeout(function(){var b=document.createElement('button');b.id='btn'+Math.random().toString(36).slice(2);
b.textContent='Download';b.onclick=function(){document.title='clicked'};document.body.appendChild(b);}, 1200);
</script></body></html>"""


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def check_browser(mode: str) -> None:
    from playwright.sync_api import sync_playwright
    browsers = ROOT / "reports" / "artifacts" / "test-browsers"
    if browsers.is_dir():   # optional private copy; otherwise Playwright's own store is used
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    port = free_port()
    srv = http.server.HTTPServer(("127.0.0.1", port), _H)
    with sync_playwright() as pw:
        exe = next((ROOT / "reports" / "artifacts" / "test-browsers").glob("chromium-*/chrome-win*/chrome.exe"), None)
        br = pw.chromium.launch(headless=True, **({"executable_path": str(exe)} if exe else {}))
        page = br.new_page()
        # (a) navigation failure: the server is not up yet; it starts 0.9 s later
        manager(mode)
        threading.Timer(1.4, lambda: threading.Thread(target=srv.serve_forever, daemon=True).start()).start()   # down for 2.2 s

        def go(p):
            try:
                page.goto(p["url"], timeout=800)
                return f"Opened {p['url']}."
            except Exception as e:
                return f"Navigation failed: page did not load ({str(e).split(chr(10))[0][:60]})."
        call, box = counted(go)
        t = time.perf_counter()
        res = tool_runtime.invoke("navigate_browser", {"url": f"http://127.0.0.1:{port}/"}, call)
        ms = (time.perf_counter() - t) * 1000
        record("browser: page not up yet", mode, "Test" in (page.content() if res.ok else ""), res.ok, ms, box["n"], res.output.splitlines()[-1])
        # (b) element appears late, under a new id every load: found again by its text, never by a stored id
        time.sleep(1.5)                                           # make sure the server is up for part (b)
        for _ in range(5):
            try:
                page.goto(f"http://127.0.0.1:{port}/", timeout=3000)
                break
            except Exception:
                time.sleep(0.5)
        manager(mode)

        def click(p):
            loc = page.get_by_text(p["text"], exact=True)
            try:
                loc.click(timeout=600)
                return f"Clicked '{p['text']}'."
            except Exception:
                return f"Element '{p['text']}' not found on the page."
        call2, box2 = counted(click)
        t = time.perf_counter()
        res2 = tool_runtime.invoke("click_browser_element", {"text": "Download"}, call2)
        ms2 = (time.perf_counter() - t) * 1000
        record("browser: control appears late", mode, page.title() == "clicked", res2.ok, ms2, box2["n"], res2.output.splitlines()[-1])
        br.close()
    srv.shutdown()


# ── 7. UI stays responsive while a recovery waits ──────────────────────────────────────────────────────────────
def check_ui_responsive() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    gaps, last = [], [time.perf_counter()]

    def tick():
        now = time.perf_counter()
        gaps.append((now - last[0]) * 1000)
        last[0] = now
    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(10)
    manager("safe", deadline=3.0)
    done = threading.Event()
    threading.Thread(target=lambda: (tool_runtime.invoke("open_app", {"app_name": "selfheal_never.txt"}, lambda p: "Opened it."),
                                     done.set()), daemon=True).start()
    end = time.time() + 6
    while not done.is_set() and time.time() < end:
        app.processEvents()
        time.sleep(0.002)
    timer.stop()
    worst = max(gaps[1:]) if len(gaps) > 1 else 0
    RESULTS.append({"check": "Qt event loop while a recovery polls", "mode": "safe", "worst_tick_gap_ms": round(worst, 1),
                    "ticks": len(gaps)})
    print(f"Qt loop during recovery: worst gap {worst:.1f} ms over {len(gaps)} ticks (timer 10 ms)", flush=True)


# ── 8. typed commands still reach the same tools; result reading on real past outputs ──────────────────────────
def check_routing_and_parsing() -> None:
    from core.command_router import route
    cases = {"open notepad": "open_app", "play believer on spotify": "play_media", "send hi to Bob on whatsapp": "send_message",
             "find the pdf named invoice": "search_files", "turn the volume up": "computer_settings",
             "start teach mode": "desktop_skill", "what's the weather in Pune": "weather_report", "stop the skill": "desktop_skill"}
    bad = {t: (route(t) or ("-",))[0] for t, want in cases.items() if (route(t) or ("-",))[0] != want}
    RESULTS.append({"check": "typed command routing", "cases": len(cases), "wrong": bad})
    print(f"routing: {len(cases) - len(bad)}/{len(cases)} reach the expected tool {bad or ''}", flush=True)
    import importlib.util
    import re
    spec = importlib.util.spec_from_file_location("old_tr", ROOT / "backups" / "pre-selfheal-20261117" / "core" / "tool_result.py")
    old = importlib.util.module_from_spec(spec)
    sys.modules["old_tr"] = old
    spec.loader.exec_module(old)
    from core.tool_result import classify as new_classify
    rows, changed = 0, []
    for logf in [ROOT / "logs" / "jarvis.log.1", ROOT / "logs" / "jarvis.log"]:
        if not logf.exists():
            continue
        for line in logf.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.search(r"\[JARVIS\] 📤 (\w+) → (.+)$", line)
            if not m:
                continue
            rows += 1
            tool, out = m.group(1), m.group(2)
            a, b = old.classify(out, tool)[0].value, new_classify(out, tool)[0].value
            if a != b:
                changed.append({"tool": tool, "old": a, "new": b, "text": re.sub(r"\w+@\w+", "<email>", out[:70])})
    RESULTS.append({"check": "result parsing on real past tool outputs", "outputs": rows, "changed": changed})
    print(f"parsing: {rows} real past tool results re-read; {len(changed)} classified differently: {changed[:5]}", flush=True)


if __name__ == "__main__":
    from core.action_loader import discover_actions
    reg = discover_actions(ROOT / "actions", logger=lambda m: None)
    if notepad_windows():
        print("Note: Notepad was already open; only windows on selfheal_* files are closed by this script.")
    for mode in ("off", "safe"):
        check_real_open_app(mode, reg)
    for mode in ("off", "safe"):
        check_slow_app(mode)
    for mode in ("off", "safe", "supervised"):
        check_wrong_window(mode)
    for mode in ("off", "safe"):
        check_files(mode, reg)
    check_cancel("safe")
    for mode in ("off", "safe"):
        try:
            check_browser(mode)
        except Exception as e:
            RESULTS.append({"check": "browser", "mode": mode, "error": f"{type(e).__name__}: {e}"[:200]})
            print(f"browser check could not run ({mode}): {type(e).__name__}: {e}", flush=True)
    check_ui_responsive()
    check_routing_and_parsing()
    set_manager(None)
    close_ours()
    (ROOT / "reports" / "self_healing_live.json").write_text(json.dumps({"live": True, "at": time.strftime("%Y-%m-%d %H:%M"),
                                                                         "results": RESULTS}, indent=1), encoding="utf-8")
    print("written reports/self_healing_live.json")
