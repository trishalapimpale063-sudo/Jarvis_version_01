"""Run the frozen intent corpus without dispatching tools or reading user settings."""
import json
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.prime.router import classify

def measure():
    cases = json.loads((ROOT / "tests/fixtures/engineering_routes.json").read_text(encoding="utf-8"))
    rows = []
    for i, (query, expected) in enumerate(cases, 1):
        start = time.perf_counter_ns()
        result = classify(query)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        actual = ("project" if result.category in ("project", "heavy") else
                  "desktop" if result.category == "B" else
                  ",".join(result.agents) if result.agents else "conversation")
        rows.append(dict(id=f"route-{i:02}", difficulty="integration", input=query, expected=expected,
                         actual=actual, status="pass" if expected == actual else "fail",
                         ms=elapsed, source="core/prime/router.py", failure="" if expected == actual else "different route"))
    times = sorted(r["ms"] for r in rows)
    return dict(rows=rows, passed=sum(r["status"] == "pass" for r in rows),
                median_ms=statistics.median(times), p95_ms=times[(95*len(times)+99)//100-1])
if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(measure(), indent=2), encoding="utf-8")
