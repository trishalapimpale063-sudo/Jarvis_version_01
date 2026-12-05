"""Exercise existing package suites in scratch copies of tracked, public project fixtures."""
from pathlib import Path
import json
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from core.prime.runtime import child_env
from core.prime.registry import Registry, VERSIONS


def suites(destination, only=None, contracts=False):
    with tempfile.TemporaryDirectory(prefix="jarvis-native-") as name:
        scratch = Path(name)
        registry = Registry(settings=scratch/"policy.json")
        rows = json.loads(destination.read_text(encoding="utf8")) if only and destination.is_file() else {}
        for rel in ("ultimate/visual_spec.py", "core/permissions.py", "core/task_engine.py"):
            dst = scratch/"Jarvis_Upgraded"/rel
            dst.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(ROOT/rel,dst)
        for peer in VERSIONS:
            pkg = registry.package(peer)
            pkg.verify()
            shutil.copytree(pkg.directory/peer, scratch/pkg.directory.name/peer,
                            ignore=shutil.ignore_patterns("__pycache__"))
        for agent in ([only] if only else VERSIONS):
            pkg = registry.package(agent)
            pkg.verify()
            work = scratch / pkg.directory.name
            work.mkdir(exist_ok=True)
            names = subprocess.check_output(["git","ls-files","-z","--","."],cwd=pkg.directory)
            for filename in names.decode("utf8").split("\0"):
                if not filename:
                    continue
                rel=Path(filename)
                if rel.parts[0] not in {agent,"tests","examples","evaluations","integrations","agent.json","pyproject.toml","README.md","LICENSE"}:
                    continue
                src=pkg.directory/rel
                if src.is_file() and src.resolve()==src:
                    dst=work/rel
                    dst.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(src,dst)
            if agent == "quantum":
                # Its legacy desktop plugin locates Python relative to the package. Keep that
                # layout in scratch and reuse the approved interpreter's installed libraries.
                import venv
                venv.EnvBuilder(with_pip=False).create(work/".venv")
                sites = subprocess.check_output([str(pkg.python), "-I", "-c",
                    "import site; print('\\n'.join(site.getsitepackages()))"], text=True).splitlines()
                local = work/".venv"/"Lib"/"site-packages"
                local.mkdir(parents=True, exist_ok=True)
                (local/"existing-runtime.pth").write_text("\n".join(sites),encoding="utf8")
                installed = ROOT/"plugins"/"quantum_analysis.py"
                if installed.is_file():
                    copy = scratch/"Jarvis_Upgraded"/"plugins"/installed.name
                    copy.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(installed,copy)
            env=child_env()
            env[agent.upper()+"_REFERENCE_ROOT"] = str(scratch)
            for peer in VERSIONS:
                peer_path = scratch/registry.package(peer).directory.name/peer
                env[f"{agent.upper()}_{peer.upper()}_REFERENCE"] = str(peer_path.parent if agent in {"oracle","athena"} else peer_path)
            env.update(PYTHONUTF8="1",PYTHONDONTWRITEBYTECODE="1")
            if contracts:
                result_file=scratch/(agent+"-cases.json")
                command=[str(pkg.python),"-B",str(ROOT/"tools/engineering_native_cases.py"),agent,str(result_file)]
                subprocess.run(command,cwd=work,env=env,check=True,timeout=300)
                rows[agent]=json.loads(result_file.read_text(encoding="utf8"))
                destination.write_text(json.dumps(rows,indent=2),encoding="utf8")
                print(agent, len(rows[agent]),flush=True)
                continue
            command=[str(pkg.python),"-m","unittest","discover","-s","tests","-v"]
            if (work/"tests/__init__.py").exists():
                command.extend(["-t","."])
            try:
                p=subprocess.run(command,cwd=work,env=env,capture_output=True,text=True,encoding="utf8",errors="replace",timeout=300)
                log=p.stderr+"\n"+p.stdout
                result=re.search(r"Ran (\d+) tests? in ([.\d]+)s",log)
                cases=re.findall(r"^test_\w+ \(([\w.]+)\) \.\.\. (ok|skipped[^\n]*|FAIL|ERROR)",log,re.M)
                skips = re.search(r"^OK \(skipped=(\d+)\)",log,re.M)
                rows[agent]=dict(code=p.returncode,cases=int(result[1]) if result else None,seconds=float(result[2]) if result else None,
                                 skipped=int(skips[1]) if skips else 0,outcomes=dict(cases),
                                 errors=re.findall(r"^(?:FAIL|ERROR): (.+)$",log,re.M))
            except subprocess.TimeoutExpired:
                rows[agent]=dict(code=124,errors=["suite timeout"])
            destination.write_text(json.dumps(rows,indent=2),encoding="utf8")
            print(agent,rows[agent].get("cases"),rows[agent]["code"],flush=True)


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("out",type=Path)
    parser.add_argument("agent",nargs="?",choices=tuple(VERSIONS))
    parser.add_argument("--contracts",action="store_true")
    args=parser.parse_args()
    suites(args.out.resolve(),args.agent,args.contracts)
