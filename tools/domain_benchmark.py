"""Offline specialist benchmark. Each package runs in its own interpreter and scratch directory."""
import argparse
from datetime import datetime
from fractions import Fraction
import io
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from domain_cases import AGENTS, cases


def atlas(op, x):
    from atlas.tools.finance import TOOLS
    name = {"gross_margin":"ratio_calculator","net_margin":"ratio_calculator","balance_sheet":"statement_analyzer"}.get(op,"financial_calculator")
    spec = next(t for t in TOOLS if t.name == name)
    out = spec.run(dict(operation=op,currency="INR",**x), None, None)
    if op == "balance_sheet":
        return out["verification"][0]["status"]
    return float(out["calculations"][-1 if op == "cash_flow" else 0]["value"])


def athena(op, x):
    from athena import mathematics as m, physics
    if op == "convert":
        return physics.convert(*x)["answer"]
    if op in {"determinant","singular_inverse"}:
        return m.matrix("inverse" if op=="singular_inverse" else op,x)["data"]["value"]
    return m.symbolic("solve",x)["data"]["solution_set"]


def chronos(op, x):
    from chronos.workflow import Workflow
    from chronos.scheduling import critical_path, schedule
    tasks = [dict(id=f"t{i}",title=f"Task {i}",specialist="forge",output="fixture",criteria=["reviewed"],
                  minutes=m,needs=[f"t{k}" for k in x["needs"][i]]) for i,m in enumerate(x["minutes"])]
    w = Workflow.parse({"id":"sample","objective":"Synthetic schedule","tasks":tasks,"capacities":{"slots":x["slots"]}})
    if op == "serial_finish":
        start = "2026-12-01T09:00:00+00:00"
        return (datetime.fromisoformat(schedule(w,start)["finish"])-datetime.fromisoformat(start)).total_seconds()/60
    out = critical_path(w)
    return out["tasks"]["t1"]["slack"] if op=="slack" else out["duration"]


def forge(op, x):
    from forge.index import python_facts
    out = python_facts(x, "fixture.py")
    if op == "symbols":
        return [[s["name"],s["line"]] for s in out["symbols"]]
    if op in {"imports","entry"}:
        return out[op]
    return [s["line"] for s in out["findings"] if s["kind"]==op]


def muse(op, x):
    from muse import system
    if op == "invalid_tokens":
        tokens = system.tokens(**x)
        tokens["color"]["text"] = tokens["color"]["surface"]
        return system.validate_tokens(tokens)
    if op == "spacing":
        return system.spacing(x)
    if op == "contrast":
        return system.contrast(*["#"+"".join(f"{c:02x}" for c in rgb) for rgb in x])
    return system.convert({"rgb":x} if op=="encode" else {"hex":x})["hex" if op=="encode" else "rgb"]


def nexus(op, x):
    from nexus.numeric import Expression
    from nexus.registry import REGISTRY
    if op == "decision_expression":
        formula, values = x
        return float(Expression(formula,set(values))({k:Fraction(v) for k,v in values.items()}))
    out = REGISTRY["weighted_decision_matrix"].run(x)
    if op == "weighted_score":
        return float(next(row["value"] for row in out["calculations"] if row["name"]=="weighted_score:a"))
    return out["meta"]["leader"]


def oracle(op, x):
    from dataclasses import replace
    from oracle.records import Index, Source, Passage, canonical, cite
    if op == "canonical":
        return canonical(x)
    idx = Index()
    for j, passage in enumerate(x["docs"]):
        idx.add(Source(f"doc://approved/s{j}.txt","Supplied fixture",[Passage("line 1",passage)],"fixture"))
    if op=="deduplicate":
        return len(idx.sources)
    rows = idx.search(x["query"])
    if op=="citation":
        return cite(idx,replace(rows[0],text=x["replacement"]))
    return rows[0].text if op=="retrieve" else [r.text for r in rows]


def quantum(op, x):
    import pandas as pd
    from quantum.data.profiling import numeric_summary
    from quantum.stats import inference
    if op=="bonferroni":
        return inference.adjust_pvalues(x,op)["adjusted"]
    if op=="independence":
        return inference.independence(x,["a","b"],["c","d"])["expected"]
    return numeric_summary(pd.Series(x,dtype=float))[op]


def sentinel(op, x):
    from sentinel.dependencies import inventory, disjoint_release_range
    return [list(row) for row in inventory(*x)] if op=="inventory" else disjoint_release_range(*x)


def titan(op, x):
    from titan.schemas import ExecutionContext
    from titan.tools.registry import REGISTRY
    tools = {"cac":"marketing_metric_calculator","ltv":"marketing_metric_calculator","invalid_churn":"marketing_metric_calculator","cost_plus":"pricing_scenario_calculator"}
    keys = {"cac":"customer_acquisition_cost","ltv":"customer_lifetime_value","break_even":"break_even_units","cost_plus":"cost_plus_price"}
    args = dict(x,operation="churn_rate" if op=="invalid_churn" else op)
    if op!="invalid_churn":
        args["currency"]="INR"
    out = REGISTRY[tools.get(op,"business_calculator")].run(args,ExecutionContext(),None)
    return float(next(r["value"] for r in out["calculations"] if r["name"]==keys.get(op,op)))


def matches(actual, expected):
    if type(expected) in (float,int):
        return type(actual) in (float,int) and math.isclose(actual,expected,rel_tol=2e-6,abs_tol=1e-8)
    if isinstance(expected,list):
        return isinstance(actual,list) and len(actual)==len(expected) and all(matches(a,b) for a,b in zip(actual,expected))
    return type(actual) is type(expected) and actual == expected


def child(agent, directory):
    directory = Path(directory)
    sys.path.insert(0,str(directory))
    rows = []
    for item in cases(agent):
        tick = time.perf_counter()
        detail = ""
        try:
            actual = globals()[agent](item["operation"],item["input"])
        except Exception as exc:
            detail = type(exc).__name__ + ": " + str(exc)[:240]
            actual = "rejected" if (isinstance(exc, ValueError) or type(exc).__name__ == "TaskError") else None
        passed = matches(actual,item["expected"])
        rows.append(dict(item, actual=actual, status="pass" if passed else "fail",
                         failure="" if passed else detail or "Reference mismatch", diagnostic=detail,
                         ms=(time.perf_counter()-tick)*1000,source=f"{directory.name}/{agent}"))
    return rows


def run(destination, revision):
    sys.path.insert(0,str(ROOT))
    from core.prime.registry import Registry
    from core.prime.runtime import child_env
    with tempfile.TemporaryDirectory(prefix="jarvis-domain-") as scratch:
        tmp = Path(scratch)
        reg = Registry(settings=tmp/"policy.json")
        all_rows = []
        for agent in AGENTS:
            pkg = reg.package(agent)
            pkg.verify()
            directory = pkg.directory
            if revision:
                rel = "Agents/"+directory.name+"/"+agent
                archive = subprocess.check_output(["git","archive","--format=zip",revision,rel],cwd=ROOT.parent)
                with zipfile.ZipFile(io.BytesIO(archive)) as z:
                    z.extractall(tmp)
                directory = tmp/"Agents"/directory.name
            command=[str(pkg.python),"-I","-B",str(Path(__file__).resolve()),"--child",agent,str(directory)]
            try:
                p = subprocess.run(command,cwd=tmp,env=child_env(),capture_output=True,text=True,encoding="utf8",errors="replace",timeout=90,check=True)
                rows=json.loads(p.stdout)
            except (subprocess.SubprocessError,ValueError) as exc:
                rows=[dict(row,status="blocked",actual=None,ms=None,source=agent,failure=(getattr(exc,"stderr","") or str(exc))[-350:]) for row in cases(agent)]
            all_rows.extend(rows)
            destination.write_text(json.dumps(all_rows,indent=2),encoding="utf8")
            print(agent, sum(row["status"]=="pass" for row in rows), "/",len(rows),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--child",nargs=2)
    parser.add_argument("--baseline",help="Outer Git revision to read approved package sources from")
    parser.add_argument("--out",type=Path)
    args=parser.parse_args()
    if args.child:
        print(json.dumps(child(*args.child)))
    else:
        run(args.out.resolve(),args.baseline)
