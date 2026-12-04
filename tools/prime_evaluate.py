"""Reproducible local routing, desktop and controlled-workload measurements."""
import argparse
import asyncio
import io
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BASE = "b773016f336436228bfabc248978baa07862e5ec"
sys.path.insert(0, str(ROOT))


def routing():
    from core.prime.router import classify
    rows = json.loads((ROOT / "tests/fixtures/prime_routing.json").read_text())
    timings = []
    for row in rows:
        start = time.perf_counter_ns()
        result = classify(row["question"])
        timings.append((time.perf_counter_ns() - start) / 1e6)
        row.update(actual_category=result.category, actual_agents=list(result.agents),
                   correct=result.category == row["category"] and list(result.agents) == row["agents"])
    return {"cases": rows, "correct": sum(r["correct"] for r in rows), "n": len(rows),
            "median_ms": statistics.median(timings), "max_ms": max(timings),
            "unnecessary": sum(len(set(r["actual_agents"]) - set(r["agents"])) for r in rows)}


CHILD = r"""
import json,os,pathlib,sys,time,statistics
root=pathlib.Path.cwd()
sys.path.insert(0,str(root))
os.environ.update(QT_QPA_PLATFORM="offscreen",JARVIS_DISABLE_INDEXING="1")
if sys.argv[1]=="ui":
 import psutil
 start=time.perf_counter()
 from PyQt6.QtWidgets import QApplication
 import ui
 app=QApplication([])
 win=ui.MainWindow(str(root/"config/jarvis.ico"));win.resize(1280,800);win.show();app.processEvents()
 ready=time.perf_counter()-start;proc=psutil.Process();proc.cpu_percent(None)
 end=time.perf_counter()+3
 while time.perf_counter()<end:
  app.processEvents();time.sleep(.02)
 print("PRIME_RESULT "+json.dumps({"offscreen_ready_ms":ready*1000,"idle_cpu_percent_one_core":proc.cpu_percent(None),"working_set_mib":proc.memory_info().rss/2**20}))
else:
 from core import brain,llm_router as router,omniroute
 totals={}
 def local(messages,**options):
  if totals.get("calls",0)>=2:raise ValueError("Parent call budget")
  totals["calls"]=totals.get("calls",0)+1
  import requests
  body={"model":sys.argv[2],"messages":[{"role":m["role"],"content":m["content"]} for m in messages],"stream":False,"max_tokens":512}
  if len(json.dumps(body).encode())>32000:raise ValueError("Input allowance")
  with requests.Session() as s:
   s.trust_env=False
   r=s.post("http://127.0.0.1:11434/v1/chat/completions",json=body,timeout=(1,35),allow_redirects=False)
   r.raise_for_status();raw=r.json()
  u=raw["usage"];totals["input"]=u["prompt_tokens"];totals["output"]=u["completion_tokens"]
  return router._parse_full(raw)
 router.chat=local
 t=time.perf_counter();reply=brain.Brain().handle(sys.argv[3],speak=False)
 print("PRIME_RESULT "+json.dumps({"text":reply,"latency_ms":(time.perf_counter()-t)*1000,"tokens":totals}))
"""


def disposable_sources(tmp, baseline=BASE):
    archive = subprocess.check_output(["git", "archive", "--format=zip", baseline], cwd=ROOT)
    copies = []
    for label in ("before", "after"):
        dest = tmp / label
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            z.extractall(dest)
        (dest / "config/api_keys.json").write_text('{"keys_setup_done":true,"os_system":"windows"}')
        if label == "after":
            for rel in ["main.py", "ui.py", "core/brain.py", "core/omniroute.py", "core/permissions.py",
                        "ultimate/panel.py", "ultimate/agents.py","core/air_cursor.py","core/air_cursor_ui.py",
                        "core/hand_tracker.py","core/cursor_controller.py","core/gesture_engine.py"]:
                shutil.copy2(ROOT / rel, dest / rel)
            shutil.copytree(ROOT/"core/prime", dest/"core/prime", dirs_exist_ok=True,ignore=shutil.ignore_patterns("__pycache__"))
        copies.append(dest)
    return copies


def child(root, *args):
    env = {k:v for k,v in os.environ.items() if k.upper() in {
        "PATH","SYSTEMROOT","SYSTEMDRIVE","WINDIR","USERPROFILE","APPDATA","LOCALAPPDATA","TEMP","TMP","PROGRAMDATA"}}
    env["PYTHONIOENCODING"] = "utf-8"
    reply = subprocess.run([sys.executable, "-B", "-c", CHILD, *args], cwd=root, env=env,
                           capture_output=True, timeout=60, encoding="utf-8", errors="replace")
    if reply.returncode:
        raise RuntimeError(reply.stderr[-1000:])
    return json.loads(next(s.removeprefix("PRIME_RESULT ") for s in reversed(reply.stdout.splitlines())
                           if s.startswith("PRIME_RESULT ")))


def performance(baseline=BASE):
    with tempfile.TemporaryDirectory(prefix="prime-performance-") as tmp:
        roots = disposable_sources(Path(tmp),baseline)
        return {label:[child(root, "ui") for _ in range(3)] for label,root in zip(("before","after"), roots)}


def durable_comparison(agents, question, model):
    from contextlib import redirect_stdout
    from core import task_engine
    from core.prime.artifacts import checked
    from core.prime.projects import Projects
    from core.prime.registry import Registry
    from core.prime.runtime import Coordinator,Route
    with tempfile.TemporaryDirectory() as scratch, redirect_stdout(io.StringIO()):
        root=Path(scratch)
        registry=Registry(settings=root/"policy.json")
        for agent in agents:
            registry.assign_local(agent,model)
        original=task_engine.CHECKPOINT_DIR
        task_engine.CHECKPOINT_DIR=root/"engine"
        service=Projects(root/"projects",Coordinator(registry))
        try:
            key=service.submit(Route("heavy",agents,question))
            service.pool.shutdown(wait=True)
            row=service.rows[key]
            folder=service.root/key
            receipt=row["artifacts"]["report.md"]
            if not checked(folder,receipt):
                raise ValueError("Benchmark report failed its hash check")
            usage=[json.loads((folder/(a+".json")).read_text(encoding="utf-8"))["usage"] for a in agents]
            return ((folder/"report.md").read_text(encoding="utf-8"),row["elapsed"]*1000,row["status"].lower(),
                    *(sum(item[k] for item in usage) for k in ("model_calls","reported_input_tokens","reported_output_tokens")))
        finally:
            service.pool.shutdown(wait=True)
            task_engine.CHECKPOINT_DIR=original


def comparison(model):
    from core.prime.gateway import LocalGateway
    from core.prime.router import Route
    from core.prime.runtime import Coordinator
    from core.prime.sdk import Limits
    from core.prime.synthesis import answer
    if model not in LocalGateway.installed():
        raise ValueError("Select an installed local model")
    host = Coordinator()
    outputs, rows = [], []
    cases = [("negative", "Find angular momentum for I=2 kg*m^2 and angular velocity -3 rad/s", -6),
             ("positive", "Find angular momentum for I=3 kg*m^2 and angular velocity 4 rad/s", 12),
             ("zero", "Find angular momentum for I=4 kg*m^2 and angular velocity 0 rad/s", 0)]
    groups = {"A": (), "B": ("athena",), "C": ("athena","quantum"), "D": ("athena","quantum","nexus")}
    with tempfile.TemporaryDirectory(prefix="prime-comparison-") as tmp:
        baseline, _ = disposable_sources(Path(tmp))
        for ident, question, expected in cases:
            for label, agents in groups.items():
                if label=="D":
                    reply,ms,status,calls,inp,out=durable_comparison(agents,question,model)
                elif agents:
                    r = asyncio.run(host.run(Route("C" if label=="B" else "D",agents,question),
                        limits=Limits(seconds=35,model_calls=2,output_tokens=512),gateway=LocalGateway(model)))
                    reply, ms, status, u = answer(r), r["elapsed_ms"], r["status"], r["usage"]
                    calls, inp, out = u["model_calls"],u["reported_input_tokens"],u["reported_output_tokens"]
                else:
                    r = child(baseline, "brain", model, question)
                    reply, ms, u = r["text"],r["latency_ms"],r["tokens"]
                    calls,inp,out = u.get("calls",0),u.get("input",0),u.get("output",0)
                    status = "completed" if reply and "wrong on my side" not in reply else "failed"
                clean = reply.replace("−","-").replace("**","").replace("\\,"," ").replace("\\cdot","*")
                correct = bool(re.search(r"(?<![\d.-])" + str(expected) + r"(?:\.0+)?\s*(?:\\?text\{)?(?:kg|kilogram)", clean,re.I))
                rows.append({"configuration":label,"task_id":ident,"correct":correct,"completed":status=="completed",
                             "failed":status=="failed","latency_ms":ms,"model_calls":calls,"input_tokens":inp,"output_tokens":out})
                outputs.append({"configuration":label,"task_id":ident,"text":reply,"status":status})
        configs = {k:{"description":str(v or "Direct Brain"),"model":model,"evidence":"Same numeric user input",
                      "tools":"Original desktop" if k=="A" else ", ".join(v),"token_budget":"4096 parent output, 32000 input" if k=="D" else "512 output, 32000 input",
                      "dataset":"Angular momentum, three signed SI values","evaluation_criteria":"Expected number followed by mass unit",
                      "environment":"Same Windows host, loopback inference"} for k,v in groups.items()}
        pkg=host.registry.package("quantum");pkg.verify()
        script="import sys,json;sys.path.insert(0,sys.argv[1]);from quantum.benchmarks.multi_agent import analyze;print(json.dumps(analyze(**json.load(sys.stdin))))"
        raw=subprocess.check_output([str(pkg.python),"-I","-B","-c",script,str(pkg.directory)],input=json.dumps(
            {"configs":configs,"results":rows}),text=True,timeout=30)
        return {"records":rows,"answers":outputs,"quantum":json.loads(raw),"api_cost_usd":0}


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=("routing","performance","comparison"))
    parser.add_argument("--local-model")
    parser.add_argument("--baseline",default=BASE)
    args=parser.parse_args()
    out = routing() if args.mode=="routing" else performance(args.baseline) if args.mode=="performance" else comparison(args.local_model)
    print(json.dumps(out, indent=2))
