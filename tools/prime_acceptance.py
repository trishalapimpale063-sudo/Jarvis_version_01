"""Exercise ten installed native packages with synthetic, local-only task inputs."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.prime.registry import Registry
from core.prime.router import Route
from core.prime.runtime import Coordinator, snapshot


CASES = {
    "athena": ("Find angular momentum for I=2 kg*m^2 and angular velocity -3 rad/s", None),
    "atlas": ("Explain compound interest.", None),
    "titan": ("Evaluate a startup idea for a homework planner.", None),
    "forge": ("Review this code.", ("example.py", b"def area(width, height):\n    return width * height\n")),
    "oracle": ("What does the bulletin say about indexing?", ("bulletin.txt", b"Orchid indexes notes offline.")),
    "nexus": ("Compare two development strategies.", None),
    "quantum": ("Analyze this CSV dataset.", ("sample.csv", b"item,units\nred,2\nblue,4\ngreen,6\n")),
    "muse": ("Design a modern website interface.", None),
    "sentinel": ("Review this application's permissions.", ("AndroidManifest.xml",
                 b'<manifest xmlns:android="http://schemas.android.com/apk/res/android"><uses-permission android:name="android.permission.CAMERA"/></manifest>')),
    "chronos": ("Plan the development of a software application.", None),
}


async def main():
    with tempfile.TemporaryDirectory(prefix="prime-acceptance-") as directory:
        host = Coordinator(Registry(settings=Path(directory)/"agents.json"))
        rows = {}
        for agent, (query, file) in CASES.items():
            scopes = [snapshot(agent, *file)] if file else []
            rows[agent] = await host.run(Route("C", (agent,), query), scopes=scopes)
        return rows


if __name__ == "__main__":
    reports = asyncio.run(main())
    print(json.dumps(reports, indent=2))
    raise SystemExit(int(any(not r["results"] or r["errors"] for r in reports.values())))
