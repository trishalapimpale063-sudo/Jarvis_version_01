"""Print the candidate digest for a reviewed package. Never updates the trust list."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core.prime.approved import DIGESTS
from core.prime.registry import Registry, VERSIONS

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent",choices=sorted(VERSIONS))
    agent=parser.parse_args().agent
    pkg=Registry().package(agent)
    proposed=pkg.fingerprint()
    print(f"{agent} {pkg.manifest.version}\nApproved   {DIGESTS[agent]}\nCandidate  {proposed}")
    sys.exit(0 if proposed==DIGESTS[agent] else 1)
