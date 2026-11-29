"""
tools/self_healing_bench.py — before/after measurement of the Self-Healing Agent on a SIMULATED fault set.

    python tools/self_healing_bench.py            prints a table and writes reports/self_healing_bench.json

Each scenario is a fake tool with injected faults, run through the real core/tool_runtime.invoke doorway twice: with the
Self-Healing mode "off" (JARVIS as before) and "safe". A task counts as completed only when the fake world reached the
intended state (verified), never because a tool said so. Nothing touches the real desktop or sends anything.
Also measures the overhead added to a normal, successful call, and the real cost of one desktop state read on this PC.
"""
from __future__ import annotations

import json
import os
import statistics as st
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.mkdtemp(prefix="sh_bench_")
os.environ.setdefault("JARVIS_AUDIT_LOG", os.path.join(_tmp, "a.jsonl"))

from core import tool_runtime                                         # noqa: E402
from core.self_healing import policies                                # noqa: E402
from core.self_healing.observe import StateObserver                   # noqa: E402
from core.self_healing.records import ExecutionLedger, IncidentLog, RecoveryMemory   # noqa: E402
from core.self_healing.recovery_manager import RecoveryManager, set_manager          # noqa: E402


class World(StateObserver):
    def __init__(self):
        self.wins, self.front, self.polls, self.appear_at, self.sent = [], {}, 0, {}, 0

    def add(self, proc, title, front=True):
        w = {"process": proc, "title": title, "hwnd": len(self.wins) + 1, "minimized": False}
        self.wins.append(w)
        if front:
            self.front = w

    def active(self):
        return dict(self.front)

    def windows(self):
        self.polls += 1
        for p, n in list(self.appear_at.items()):
            if self.polls >= n and not any(w["process"] == p for w in self.wins):
                self.add(p, p.title(), front=False)
        return list(self.wins)

    def dialog(self):
        return None

    def activate(self, hwnd):
        self.front = next(w for w in self.wins if w["hwnd"] == hwnd)
        return True

    def path_exists(self, p):
        return False

    def sleep(self, s):
        pass


def scenarios():
    """(name, tool, args, setup(world) -> call, goal(world, result) -> bool)"""
    def slow_app(w):
        w.appear_at["notepad.exe"] = 3
        return lambda p: "Opened Notepad."

    def wrong_front(w):
        w.add("code.exe", "proj - Visual Studio Code", front=False)
        w.add("chrome.exe", "News - Google Chrome")
        return lambda p: "Switched."

    def flaky_net(w):
        n = {"i": 0}

        def call(p):
            n["i"] += 1
            return "Search failed: network error." if n["i"] <= 2 else "Results: 3 items."
        return call

    def moved_element(w):
        n = {"i": 0}

        def call(p):
            n["i"] += 1
            return "Element 'Download' not found on the page." if n["i"] == 1 else "Clicked 'Download'."
        return call

    def missing_element(w):
        return lambda p: "Element 'Download' not found on the page."

    def uncertain_send(w):
        def call(p):
            w.sent += 1
            return "NOT VERIFIED: I pressed send but could not confirm the message left the box."
        return call

    def dead_service(w):
        return lambda p: "Could not reach the weather service (network error)."

    return [
        ("app slow to start", "open_app", {"app_name": "Notepad"}, slow_app, lambda w, r: any(x["process"] == "notepad.exe" for x in w.wins) and r.ok),
        ("wrong window in front", "switch_window", {"title": "Visual Studio Code"}, wrong_front, lambda w, r: w.front.get("process") == "code.exe" and r.ok),
        ("network blips twice", "web_search", {"query": "q"}, flaky_net, lambda w, r: r.ok and "Results" in r.output),
        ("element moved", "click_browser_element", {"text": "Download"}, moved_element, lambda w, r: r.ok),
        ("element gone (must stop)", "click_browser_element", {"text": "Download"}, missing_element, lambda w, r: not r.ok),
        ("uncertain send (must not resend)", "send_message", {"receiver": "Bob", "message_text": "hi", "platform": "WhatsApp"},
         uncertain_send, lambda w, r: w.sent == 1 and not r.ok),
        ("service down (must stop)", "weather_report", {"city": "Pune"}, dead_service, lambda w, r: not r.ok),
    ]


def run(mode: str) -> dict:
    rows, lat = [], []
    for name, tool, args, setup, goal in scenarios():
        w = World()
        s = {**policies.DEFAULTS, "mode": mode, "step_deadline": 5.0}
        log = IncidentLog(Path(_tmp) / f"{mode}.jsonl")
        m = RecoveryManager(observer=w, memory=RecoveryMemory(Path(_tmp) / f"{mode}_{name[:8]}.json"), log=log,
                            ledger=ExecutionLedger(), settings_fn=lambda s=s: s, sleep=lambda x: None,
                            bus_run=lambda t, a: tool_runtime.ToolResult.from_output(t, "Opened."))
        set_manager(m)
        tool_runtime.reset()
        call = setup(w)
        calls = {"n": 0}

        def counted(p, call=call):
            calls["n"] += 1
            return call(p)
        t0 = time.perf_counter()
        r = tool_runtime.invoke(tool, args, counted)
        ms = (time.perf_counter() - t0) * 1000
        # a second identical request right after (what a user or model often does): must not duplicate a send
        if tool == "send_message":
            tool_runtime.invoke(tool, args, counted)
        ok = goal(w, r)
        claimed = r.ok
        rows.append({"scenario": name, "goal_met": ok, "claimed_success": claimed, "false_success": claimed and not ok,
                     "tool_calls": calls["n"], "duplicate_sends": max(0, w.sent - 1), "ms": round(ms, 2)})
        lat.append(ms)
    set_manager(None)
    return {"mode": mode, "rows": rows, "completed": sum(r["goal_met"] for r in rows), "total": len(rows),
            "false_success": sum(r["false_success"] for r in rows), "duplicate_sends": sum(r["duplicate_sends"] for r in rows),
            "tool_calls": sum(r["tool_calls"] for r in rows), "mean_ms": round(st.mean(lat), 2),
            "p95_ms": round(sorted(lat)[max(0, int(len(lat) * 0.95) - 1)], 2)}


def overhead() -> dict:
    out = {}
    for mode in ("off", "safe"):
        s = {**policies.DEFAULTS, "mode": mode}
        set_manager(RecoveryManager(observer=World(), memory=RecoveryMemory(Path(_tmp) / "o.json"), log=IncidentLog(Path(_tmp) / "o.jsonl"),
                                    settings_fn=lambda s=s: s))
        t = []
        for _ in range(2000):
            a = time.perf_counter()
            tool_runtime.invoke("web_search", {"query": "x"}, lambda p: "Results.")
            t.append((time.perf_counter() - a) * 1e6)
        out[mode] = round(st.median(t), 1)
    set_manager(None)
    real = []
    try:
        o = StateObserver()
        for _ in range(20):
            a = time.perf_counter()
            o.active()
            o.windows()
            o.dialog()
            real.append((time.perf_counter() - a) * 1000)
    except Exception:
        pass
    return {"successful_call_us": out, "real_state_read_ms": round(st.median(real), 2) if real else None}


if __name__ == "__main__":
    before, after = run("off"), run("safe")
    oh = overhead()
    print(f"{'scenario':36s} {'OFF goal/calls':>15s} {'SAFE goal/calls':>16s}")
    for b, a in zip(before["rows"], after["rows"]):
        print(f"{b['scenario']:36s} {str(b['goal_met']):>6s}/{b['tool_calls']:<8d} {str(a['goal_met']):>7s}/{a['tool_calls']:<8d}")
    for r in (before, after):
        print(f"{r['mode']:>5s}: completed {r['completed']}/{r['total']}, false successes {r['false_success']}, duplicate sends "
              f"{r['duplicate_sends']}, tool calls {r['tool_calls']}, mean {r['mean_ms']} ms, p95 {r['p95_ms']} ms")
    print(f"overhead on a successful call: off {oh['successful_call_us']['off']} µs, safe {oh['successful_call_us']['safe']} µs; "
          f"one real desktop state read: {oh['real_state_read_ms']} ms")
    out = ROOT / "reports" / "self_healing_bench.json"
    out.write_text(json.dumps({"simulated": True, "before": before, "after": after, "overhead": oh,
                               "measured_at": time.strftime("%Y-%m-%d %H:%M")}, indent=1), encoding="utf-8")
