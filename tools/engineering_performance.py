"""Repeat identical cold-window and specialist workloads in source-only desktop copies."""
import argparse
import asyncio
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT=Path(__file__).resolve().parents[1]
REPO=ROOT.parent
REV="722d8ef449259a987bb86b8ba94e612946c4c72a"
FOLDERS={"core","actions","memory","integrations","plugins","dashboard","anywhere","ultimate"}


def snapshot(revision,dest):
    dest.mkdir()
    # Only distribute named source types. Never archive configuration, notebooks, logs or memory stores.
    paths=subprocess.check_output(["git","ls-tree","-r","--name-only",revision,"Jarvis_Upgraded"],cwd=REPO).decode().splitlines()
    keep=[]
    for name in paths:
        rel=Path(name).relative_to("Jarvis_Upgraded")
        if ((len(rel.parts)==1 or rel.parts[0] in FOLDERS) and rel.suffix in {".py",".html",".css",".js",".svg"}) or rel.as_posix()=="config/jarvis.ico":
            keep.append(name)
    for start in range(0,len(keep),50):
        raw=subprocess.check_output(["git","archive","--format=zip",revision,*keep[start:start+50]],cwd=REPO)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for member in archive.namelist():
                if member.endswith("/"):
                    continue
                path=dest/Path(member).relative_to("Jarvis_Upgraded")
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(archive.read(member))
    (dest/"config").mkdir(exist_ok=True)
    (dest/"config/api_keys.json").write_text('{"keys_setup_done":true,"os_system":"windows"}')


def measure(kind):
    import psutil
    process=psutil.Process()
    sys.path.insert(0,str(Path.cwd()))
    if kind=="ui":
        start=time.perf_counter()
        from PyQt6.QtWidgets import QApplication
        import ui
        app=QApplication([])
        win=ui.MainWindow(str(Path.cwd()/"config/jarvis.ico"))
        win.show()
        app.processEvents()
        ready=(time.perf_counter()-start)*1000
        process.cpu_percent(None)
        end=time.monotonic()+1.0
        while time.monotonic()<end:
            app.processEvents()
            time.sleep(.02)
        info=process.memory_info()
        return dict(ready_ms=ready,peak_process_mib=getattr(info,"peak_wset",info.rss)/2**20,
                    rss_mib=info.rss/2**20,idle_cpu_percent_one_core=process.cpu_percent(None))
    from core.prime.runtime import Coordinator, Route
    from core.prime.registry import Registry
    from core.prime.sdk import Limits
    from core.prime.synthesis import answer
    agents=("athena",) if kind=="single" else ("athena","nexus")
    host=Coordinator(Registry(REPO/"Agents",Path.cwd()/"config/synthetic-policy.json"))
    query="Find angular momentum for I=2 kg*m^2 and angular velocity -3 rad/s"
    result=asyncio.run(host.run(Route("C" if len(agents)==1 else "D",agents,query),limits=Limits(seconds=30)))
    rendered=answer(result)
    return dict(input=query,expected="signed angular momentum -6 kg m²/s",actual=rendered,
                meets_numeric_rubric=bool(re.search(r"(?<![\d.])-6(?:\.0+)?\s*(?:kg|kilogram)",rendered.replace("−","-"),re.I)),
                status=result["status"],elapsed_ms=result["elapsed_ms"],usage=result["usage"],errors=result["errors"],
                workers=[dict(agent=r["agent_id"],ms=r["elapsed_ms"],status=r["status"]) for r in result["results"]])


def timed_child(command, env, root):
    import psutil
    start=time.monotonic()
    proc=psutil.Popen(command,env=env,cwd=root,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                      encoding="utf8",errors="replace")
    peak=0
    cpu={}
    try:
        while True:
            try:
                members=[proc,*proc.children(recursive=True)]
            except psutil.NoSuchProcess:
                members=[]
            rss=0
            for member in members:
                try:
                    rss+=member.memory_info().rss
                    times=member.cpu_times()
                    cpu[member.pid]=times.user+times.system
                except psutil.NoSuchProcess:
                    continue
            peak=max(peak,rss)
            try:
                stdout,stderr=proc.communicate(timeout=.075)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic()-start>65:
                    raise
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    lines=[line[7:] for line in stdout.splitlines() if line.startswith("SAMPLE ")]
    data=json.loads(lines[-1]) if lines else {"error":stderr[-450:]}
    data.update(tree_sampled_peak_mib=peak/2**20,tree_sampled_cpu_seconds=sum(cpu.values()),
                tree_cpu_percent_one_core=100*sum(cpu.values())/(time.monotonic()-start))
    return data


def run(out):
    sys.path.insert(0,str(ROOT))
    from core.prime.runtime import child_env
    with tempfile.TemporaryDirectory(prefix="jarvis-perf-") as temp:
        before,after=Path(temp)/"before",Path(temp)/"after"
        snapshot(REV,before)
        shutil.copytree(before,after)
        for folder in FOLDERS:
            for src in (ROOT/folder).rglob("*.py"):
                rel=src.relative_to(ROOT)
                if "__pycache__" not in rel.parts and "prime-projects" not in rel.parts:
                    dest=after/rel
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(src,dest)
        shutil.copy2(ROOT/"ui.py",after/"ui.py")
        result={"revision":REV,"before":[],"after":[]}
        env=child_env()
        env.update(QT_QPA_PLATFORM="offscreen",JARVIS_DISABLE_INDEXING="1",PYTHONIOENCODING="utf-8")
        for idx in range(3):
            for kind in ("ui","single","review"):
                for label,root in ([("before",before),("after",after)] if idx%2==0 else [("after",after),("before",before)]):
                    sample=timed_child([sys.executable,"-B",str(Path(__file__).resolve()),"--child",kind],env,root)
                    result[label].append(dict(kind=kind,iteration=idx+1,**sample))
                    out.write_text(json.dumps(result,indent=2),encoding="utf8")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--child")
    parser.add_argument("--out",type=Path)
    args=parser.parse_args()
    if args.child:
        print("SAMPLE "+json.dumps(measure(args.child)),flush=True)
    else:
        run(args.out.resolve())
