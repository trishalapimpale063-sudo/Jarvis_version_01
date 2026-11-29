"""
tools/benchmark.py — measure JARVIS, so a claim of "faster" has a number behind it.

    python tools/benchmark.py                       this copy
    python tools/benchmark.py --root <other copy>   a backup, for a before/after comparison
    python tools/benchmark.py --only screen,memory

Reads only. It never clicks, types or sends anything. "screen" captures the current window and reads it on this PC; nothing leaves it.
"fallback" makes one small real model request with your keys. Run it on a COPY of a backup, because the app updates config/model_health.json.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
parser.add_argument("--only", default="")
args = parser.parse_args()
sys.path.insert(0, args.root)
os.chdir(args.root)
os.environ["JARVIS_DISABLE_INDEXING"] = "1"
wanted = {x for x in args.only.split(",") if x}


def want(name: str) -> bool:
    return not wanted or name in wanted


def timed(fn, n: int) -> dict:
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return {"median_ms": round(statistics.median(out), 3), "min_ms": round(min(out), 3), "max_ms": round(max(out), 3), "n": n}


results: dict = {"root": args.root}

if want("dispatch"):
    import contextlib
    import io
    from core.action_loader import ActionRecord, ActionRegistry
    rec = ActionRecord(name="web_search", description="d", parameters={"type": "OBJECT", "properties": {}}, handler=lambda parameters: "ok", file="x", valid=True)
    reg = ActionRegistry({"web_search": rec}, lambda m: None)
    results["tool_dispatch_overhead"] = timed(lambda: reg.run("web_search", {"query": "x"}, {}), 3000)

if want("task"):
    from unittest import mock
    from core import task_engine as te
    if hasattr(te, "CHECKPOINT_DIR"):
        te.CHECKPOINT_DIR = Path(tempfile.mkdtemp()) / "tasks"
    steps = [{"step_id": i, "tool_name": "web_search", "description": "d", "parameters": {"query": "q"}} for i in range(1, 6)]
    results["task_5_steps_no_screen_tools"] = timed(lambda: te.TaskExecutionEngine(logger=lambda m: None).run_workflow(steps, goal="g", runner=lambda t, p: "ok"), 5)

if want("memory"):
    from memory import memory_manager as mm
    tmp = Path(tempfile.mkdtemp()) / "m.json"
    mm.MEMORY_PATH = tmp
    targets = {"relationships": {"ayse_sister": "Ayse lives in Pune and studies medicine", "father_name": "Ramesh works at the railway"},
               "preferences": {"favorite_music": "Arijit Singh songs in the evening", "coffee_order": "strong filter coffee without sugar"},
               "projects": {"kestrel_migration": "moving the billing database before March", "jarvis_assistant": "desktop voice assistant written in Python"},
               "identity": {"home_city": "Pune", "birthday": "14 August"}}
    store = {**mm._empty_memory(), "notes": {f"note_{i}": {"value": f"miscellaneous reminder number {i} about groceries and errands", "updated": "2026-01-01"} for i in range(400)}}
    for c, items in targets.items():
        store.setdefault(c, {}).update({k: {"value": v, "updated": "2026-10-01"} for k, v in items.items()})
    mm.save_memory(store)
    cases = [("who is my sister", "ayse_sister"), ("what about my behen", "ayse_sister"), ("my dad", "father_name"), ("what songs do I like", "favorite_music"),
             ("how do I take my coffee", "coffee_order"), ("billing database move", "kestrel_migration"), ("the migrations project", "kestrel_migration"), ("when was I born", "birthday"), ("which city do I live in", "home_city")]
    try:
        from memory import retrieval
        top = lambda q: (retrieval.retrieve(q, 1, mm.load_memory()) or [{"key": ""}])[0]["key"]
        results["memory_engine"] = "retrieval.retrieve"
    except ImportError:
        top = lambda q: next((ln.split(":")[0].split("/")[-1].replace(" ", "_") for ln in mm.search_memory(q, 1).splitlines()[1:2]), "")
        results["memory_engine"] = "search_memory"
    results["memory_top1_correct"] = f"{sum(top(q) == k for q, k in cases)}/{len(cases)}"
    results["memory_query_408_facts"] = timed(lambda: top("what songs do I like"), 30)

if want("screen"):
    from core import screen_reader as sr
    if sr.is_locked():
        results["screen"] = "skipped: PC locked"
    else:
        first = timed(lambda: sr.perceive(with_controls=False), 1)
        repeat = timed(lambda: sr.perceive(with_controls=False), 6)
        results["screen_first_look_ocr"] = first
        results["screen_repeat_look_ocr"] = repeat
        results["screen_cache"] = getattr(sr, "cache_stats", "not present")

if want("files"):
    from actions import file_controller as fc
    results["file_find_in_project"] = timed(lambda: fc.find_files(name="task_engine", path=args.root, item_type="file"), 3)

if want("browser"):
    import asyncio
    from actions import browser_control as bc
    html = Path(tempfile.mkdtemp()) / "p.html"
    html.write_text("<title>t</title><button>Go</button>", encoding="utf-8")
    s = bc._BrowserSession("chrome")
    s.start()

    async def launch():
        s._b = await s._pw.chromium.launch(headless=True)
        s._context = await s._b.new_context()
        s._page = await s._context.new_page()
    s.run(launch(), 40)
    results["browser_open_and_inspect_local_page"] = timed(lambda: (s.run(s.go_to(html.as_uri())), s.run(s.inspect_page())), 8)

    async def stop():
        await s._b.close()
    s.run(stop(), 20)

if want("fallback"):
    from core import llm_router as router
    t = time.perf_counter()
    try:
        r = router.chat([{"role": "user", "content": "Reply with the single word OK."}])
        results["model_first_answer_fresh_process"] = {"seconds": round(time.perf_counter() - t, 2), "provider": r.provider}
    except Exception as e:
        results["model_first_answer_fresh_process"] = {"seconds": round(time.perf_counter() - t, 2), "error": type(e).__name__}

print("BENCH " + json.dumps(results, ensure_ascii=False), flush=True)
os._exit(0)
