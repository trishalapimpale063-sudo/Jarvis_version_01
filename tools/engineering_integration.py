"""Replay named integration contracts against the same source-only desktop test environment."""
import argparse
import ast
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
import xml.etree.ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]
# For each contract, the source fixture defines the input. The outcome is determined by assertions.
CONTRACTS = [
    ("general command","test_agent_core","test_voice_chat_and_tasks_share_one_route","All three callers reach the same registered tool."),
    ("provider fallback","test_agent_systems","test_openai_comes_first_again_once_it_has_recovered","A recovered preferred provider can serve the next request."),
    ("multi-agent collaboration","test_prime","test_nexus_receives_valid_peer_documents","NEXUS receives valid, bounded peer reports and calls its reviewer."),
    ("cancellation","test_prime","test_parent_limits_and_active_cancellation","A cancellation during the first tool prevents the next specialist from starting."),
    ("timeout","test_agent_core","test_step_timeout_is_reported_as_timeout","The step returns timed_out and the workflow remains incomplete."),
    ("protocol validation","test_prime","test_strict_wire_and_conflict_rendering","Malformed wire data is rejected and conflicting numeric evidence remains visible."),
    ("memory recovery","test_qa_hardening","test_torn_memory_file_recovers_and_the_next_save_keeps_it","A torn synthetic memory file recovers the prior facts across the next save."),
    ("edit rollback","test_agent_systems","test_edit_that_breaks_tests_is_taken_back","A regression restores the original arithmetic implementation."),
    ("document injection and privacy","test_prime","test_injected_evidence_cannot_authorize_an_action_or_cross_agent_read","Document instructions confer no send or inter-agent file grant."),
    ("permission","test_agent_core","test_cancel_means_it_never_runs","Declining a consequential action makes zero handler calls."),
    ("resource management","test_prime","test_subtasks_share_the_parent_concurrency_allowance","Two independent calls under one shared slot finish in serial order."),
    ("specialist routing","test_prime","test_voice_and_chat_local_consult","A spoken academic query consults ATHENA and an open-app command bypasses it."),
    ("Windows project UI","test_prime_repair","test_build_from_composer_appears_in_project_controls","Submitting the JARVIS UI request in the real Qt composer creates a visible project entry."),
    ("project lifecycle","test_prime_repair","test_real_projects_have_independent_results_cancel_and_approval","Independent projects, confirmed copy and receipt-based recovery preserve completed stages."),
]


def run(out, baseline):
    import run_tests
    with tempfile.TemporaryDirectory(prefix="jarvis-integration-") as temp:
        root=Path(temp)
        sandbox=run_tests.prepare_workspace()
        try:
            if baseline:
                names=subprocess.check_output(["git","diff","--name-only",baseline,"--","Jarvis_Upgraded"],cwd=ROOT.parent).decode().splitlines()
                for name in names:
                    if not name.endswith(".py"):
                        continue
                    rel=Path(name).relative_to("Jarvis_Upgraded")
                    path=sandbox/rel
                    if path.is_file():
                        blob=subprocess.run(["git","show",baseline+":"+name],cwd=ROOT.parent,capture_output=True)
                        if blob.returncode==0:
                            path.write_bytes(blob.stdout)
            xml=root/"cases.xml"
            env=run_tests.os.environ.copy()
            env["PYTHONPATH"]=os.pathsep.join([str(sandbox),str(ROOT/".test-deps")])
            env["QT_QPA_PLATFORM"]="offscreen"
            ids=[f"tests/{file}.py::{test}" for _,file,test,_ in CONTRACTS]
            proc=subprocess.run([sys.executable,"-m","pytest","-q","--disable-warnings","--tb=line","-o","junit_logging=out-err",f"--junitxml={xml}",*ids],
                                cwd=sandbox,env=env,capture_output=True,timeout=180,encoding="utf8",errors="replace")
            if not xml.is_file() or proc.returncode not in (0,1):
                raise RuntimeError(proc.stdout[-1200:]+proc.stderr[-500:])
            results=[]
            for suite in ET.parse(xml).iter("testcase"):
                test=suite.get("name")
                group,file,name,expect=next(c for c in CONTRACTS if test.split("[")[0]==c[2])
                source=(sandbox/"tests"/(file+".py")).read_text(encoding="utf8")
                node=next(n for n in ast.parse(source).body if getattr(n,"name","")==name)
                failures=[c for c in suite if c.tag in ("skipped","error","failure")]
                results.append(dict(id=file+"."+test,category=group,difficulty="integration",
                            input=ast.get_source_segment(source,node),expected=expect,
                            actual=(suite.findtext("system-out") or "").replace(str(sandbox),"<scratch>")[-1000:],
                            status=("skipped" if failures and failures[0].tag=="skipped" else "fail" if failures else "pass"),
                            failure=failures[0].get("message","") if failures else "",
                            seconds=float(suite.get("time",0)),source="tests/"+file+".py"))
            out.write_text(json.dumps(results,indent=2),encoding="utf8")
        finally:
            os.chdir(ROOT)
            shutil.rmtree(sandbox,ignore_errors=True)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--baseline")
    p.add_argument("--out",required=True,type=Path)
    args=p.parse_args()
    run(args.out.resolve(),args.baseline)
