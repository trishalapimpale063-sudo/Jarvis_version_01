"""
tools/whatsapp_perf.py — measures the real WhatsApp send path, stage by stage, on the real app.

    python tools/whatsapp_perf.py --search-only --chat "Name"     contact search only: opens no chat, types no message
    python tools/whatsapp_perf.py --chat "Name" --runs 3          opens the chat, types a test line, erases it, never sends
    python tools/whatsapp_perf.py --chat "Name" --send            really sends ONE test line. Use only on your own test chat.

It wraps the existing functions from outside (monotonic perf_counter timers) and changes nothing they do.
Keep your hands off the PC while it runs. Results are saved in logs/whatsapp_perf_<label>.json.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("JARVIS_DISABLE_INDEXING", "1")

from core import app_driver, inputs, llm_router, vision, winrt_bridge      # noqa: E402
from core import screen_reader as sr                                       # noqa: E402

pc = time.perf_counter
EVENTS: list[dict] = []


def wrap(mod, name, label, detail=None):
    orig = getattr(mod, name)

    def inner(*a, **k):
        t0 = pc()
        try:
            return orig(*a, **k)
        finally:
            EVENTS.append({"k": label, "t0": t0, "t1": pc(), "d": detail(*a, **k) if detail else ""})
    setattr(mod, name, inner)


def install() -> None:
    real = time
    app_driver.time = SimpleNamespace(sleep=lambda s: _sleep(s), time=real.time, monotonic=real.monotonic, perf_counter=real.perf_counter)
    wrap(app_driver, "ensure_app", "ensure_app")
    wrap(app_driver, "front", "front")
    wrap(sr, "perceive", "perceive")
    wrap(sr, "grab", "capture")
    wrap(sr, "ocr_image", "ocr")
    wrap(sr, "_uia_controls", "uia")
    wrap(inputs, "click", "click")
    wrap(inputs, "press", "press", lambda k, *a, **kw: str(k))
    wrap(inputs, "type_text", "type", lambda t, *a, **kw: str(t))
    wrap(llm_router, "chat", "ai_call")
    if hasattr(inputs, "read_focused_text"):
        orig = inputs.read_focused_text

        def exact():
            r = orig()
            EVENTS.append({"k": "exact_read", "t0": pc(), "t1": pc(), "d": "ok" if r is not None else "unavailable"})
            return r
        inputs.read_focused_text = exact


def _sleep(s: float) -> None:
    t0 = pc()
    time.sleep(s)
    EVENTS.append({"k": "sleep", "t0": t0, "t1": pc(), "d": f"{s:.2f}"})


def total(kind: str, t0: float = 0.0, t1: float = 1e18) -> float:
    return sum(e["t1"] - e["t0"] for e in EVENTS if e["k"] == kind and t0 <= e["t0"] < t1)


def count(kind: str) -> int:
    return sum(1 for e in EVENTS if e["k"] == kind)


def stages(start: float, end: float, chat: str, message: str) -> dict:
    """Stage boundaries come from what the program DID (input events), so old and new code are measured alike."""
    inp = sorted((e for e in EVENTS if e["k"] in ("click", "press", "type")), key=lambda e: e["t0"])
    app = next((e for e in EVENTS if e["k"] == "ensure_app"), None)
    typed_name = next((e for e in inp if e["k"] == "type" and e["d"] == chat), None)
    typed_msg = next((e for e in inp if e["k"] == "type" and e["d"] == message), None)
    first_input = inp[0] if inp else None
    row = composer = enter = None
    if typed_name:
        row = next((e for e in inp if e["t0"] > typed_name["t1"] and e["k"] == "click"), None)
    if row:
        composer = next((e for e in inp if e["t0"] > row["t1"]), None)
    if typed_msg:
        enter = next((e for e in inp if e["t0"] > typed_msg["t1"] and e["k"] == "press" and e["d"] == "enter"), None)
    s = {}
    a_end = app["t1"] if app else start
    s["01 app window ready"] = a_end - start
    if first_input:
        s["02 first look, find search box"] = first_input["t0"] - a_end
    if typed_name and first_input:
        s["03 contact search (focus + type)"] = typed_name["t1"] - first_input["t0"]
    if typed_name and row:
        s["04 contact identification"] = row["t0"] - typed_name["t1"]
    elif typed_name:
        s["04 contact identification"] = end - typed_name["t1"]
    if row and composer:
        s["05 conversation open + header check"] = composer["t0"] - row["t0"]
    if composer and typed_msg:
        s["06 message composition"] = typed_msg["t1"] - composer["t0"]
    if typed_msg and enter:
        s["07 message check before send"] = enter["t0"] - typed_msg["t1"]
    if enter:
        s["08 send key"] = enter["t1"] - enter["t0"]
        s["09 send confirmation"] = end - enter["t1"]
    return {k: round(v, 3) for k, v in s.items()}


def report(label: str, runs: list[dict]) -> None:
    keys = sorted({k for r in runs for k in r["stages"]})
    print(f"\n{'stage':40s}" + "".join(f"  run{i + 1:<5d}" for i in range(len(runs))))
    for k in keys:
        print(f"{k:40s}" + "".join(f"  {r['stages'].get(k, float('nan')):7.2f}s" for r in runs))
    for k, name in (("total", "TOTAL"), ("sleep", "  in fixed sleeps"), ("ocr", "  in OCR"), ("uia", "  in UI Automation"),
                    ("capture", "  in screen capture"), ("input", "  in clicks and typing")):
        print(f"{name:40s}" + "".join(f"  {r[k]:7.2f}s" for r in runs))
    print(f"{'looks at the screen / AI calls':40s}" + "".join(f"  {r['perceive']}/{r['ai']}".ljust(10) for r in runs))
    for i, r in enumerate(runs, 1):
        print(f"run {i}: ok={r['ok']} exact_text_check={r.get('exact')} clipboard_unchanged={r.get('clip')} {r['summary'][:110]}")
    out = ROOT / "logs" / f"whatsapp_perf_{label}.json"
    out.write_text(json.dumps(runs, indent=1), encoding="utf-8")
    print("saved", out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat", required=True)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--label", default="run")
    ap.add_argument("--search-only", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--hide-first", action="store_true", help="close the app window to the tray first, to time a cold window")
    a = ap.parse_args()
    vision._dpi_aware()
    if sr.is_locked():
        print("The PC is locked. Unlock it and run this again.")
        return 2
    from core import app_index
    app_index.INDEX.refresh()                       # JARVIS builds this at start-up; don't count it against the send
    if a.hide_first:
        import win32con
        import win32gui
        w = sr.target_window("WhatsApp")
        if w:
            win32gui.PostMessage(w.hwnd, win32con.WM_CLOSE, 0, 0)
            time.sleep(2.5)
    install()
    message = "JARVIS timing test, please ignore"
    if a.send and a.runs != 1:
        print("--send always performs exactly one run.")
        a.runs = 1
    runs = []
    for n in range(a.runs):
        EVENTS.clear()
        if a.send:
            message = f"JARVIS timing test {time.strftime('%H:%M:%S')}"
        import pyperclip
        clip_before = pyperclip.paste()
        t0 = pc()
        if a.search_only:
            res = app_driver.search_in_app(a.chat, "WhatsApp", submit=False)
        else:
            res = app_driver.send_chat_message("WhatsApp", a.chat, message, dry_run=not a.send)
        t1 = pc()
        if a.search_only and res.get("view") is not None:
            app_driver._clear_search(res["view"].hwnd, a.chat)
        runs.append({"ok": bool(res["ok"]), "summary": res["summary"], "ask": res.get("ask"), "stages": stages(t0, t1, a.chat, message), "total": t1 - t0,
                     "sleep": total("sleep"), "ocr": total("ocr"), "uia": total("uia"), "capture": total("capture"),
                     "input": total("click") + total("press") + total("type"), "perceive": count("perceive"), "ai": count("ai_call"),
                     "exact": next((e["d"] for e in EVENTS if e["k"] == "exact_read"), "not used"), "clip": pyperclip.paste() == clip_before})
        time.sleep(2.0)
    report(a.label, runs)
    return 0 if all(r["ok"] for r in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
