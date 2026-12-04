"""Private JSON-lines bridge. Started by absolute path with Python isolated mode."""
import asyncio
import base64
import dataclasses
import importlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tomllib


def send(kind, value):
    print(json.dumps({"kind": kind, "value": value}, allow_nan=False), flush=True)


def exchange(kind, value):
    send(kind, value)
    reply = json.loads(sys.stdin.buffer.readline(2_000_001))
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["value"]


class Gateway:
    async def complete(self, request):
        return self.reply_class(**exchange("model", dataclasses.asdict(request)))


class DesignOutput:
    def artifact(self, project, extension, content):
        if extension != "html" or len(content) > 350000:
            raise ValueError("Only a bounded local interface preview is authorized")
        return exchange("html", content.decode("utf-8"))


def check_dependencies(root):
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    dependencies = ["Python" + project["requires-python"], *project["dependencies"]]
    for item in dependencies:
        spec, _, marker = item.partition(";")
        if marker.strip() == "sys_platform == 'win32'" and sys.platform != "win32":
            continue
        name, conditions = re.fullmatch(r"([\w-]+)(.*)", spec.strip()).groups()
        version = ".".join(map(str, sys.version_info[:3])) if name == "Python" else importlib.metadata.version(name)
        current = tuple(int(v) for v in re.match(r"\d+(?:\.\d+)*", version)[0].split("."))
        for op, raw in re.findall(r"(>=|<)([\d.]+)", conditions):
            limit = tuple(map(int, raw.split(".")))
            if (op == ">=" and current < limit) or (op == "<" and current >= limit):
                raise ImportError(name + " version outside approved range")


def contain_children():
    if os.name != "nt":
        return
    import ctypes as c
    from ctypes import wintypes as w

    class Basic(c.Structure):
        _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
                    ("ws_min", c.c_size_t), ("ws_max", c.c_size_t), ("processes", w.DWORD),
                    ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

    class Extended(c.Structure):
        _fields_ = [("basic", Basic), ("io", c.c_ulonglong * 6), ("limits", c.c_size_t * 4)]

    api = c.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.restype = w.HANDLE
    api.GetCurrentProcess.restype = w.HANDLE
    job = w.HANDLE(api.CreateJobObjectW(None, None))
    limit = Extended()
    limit.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not job or not api.SetInformationJobObject(job, 9, c.byref(limit), c.sizeof(limit)) or not api.AssignProcessToJobObject(job, w.HANDLE(api.GetCurrentProcess())):
        raise OSError("Worker process containment unavailable")
    # This non-inheritable handle stays open until the worker exits.


async def main():
    contain_children()
    root, name = Path(sys.argv[1]), sys.argv[2]
    venv = root / ".venv"
    if Path(sys.executable).parent.parent == venv:
        packages = venv / ("Lib/site-packages" if os.name == "nt" else
                           f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
        sys.path.append(str(packages))
    check_dependencies(root)
    spec = importlib.util.spec_from_file_location(name, root / name / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    if Path(module.__file__).resolve() != root / name / "__init__.py":
        raise ImportError("Unexpected specialist package origin")
    context_type = importlib.import_module(name + ".schemas").ExecutionContext
    if "admit_tool" not in {f.name for f in dataclasses.fields(context_type)}:
        raise ImportError("Integrated tool budget callback missing")
    packet = json.loads(sys.stdin.buffer.readline(2_000_001))
    if packet.get("health"):
        send("health", {"state": "AVAILABLE", "version": module.__version__})
        return
    req = packet["request"]
    grants = packet["grants"]
    files = {k: base64.b64decode(v, validate=True) for k, v in packet["files"].items()}
    permissions = set()
    if files:
        permissions.add("file_read")
    if name == "forge":
        permissions.add("knowledge_read")
    if grants["online"]:
        permissions.add("research_read")
    if grants["model"]:
        permissions.add("model_use")
    args = {"allowed_tools": frozenset(req["allowed_tools"]), "permissions": frozenset(permissions),
            "cancel": asyncio.Event(), "retry_limit": 0, "model": grants.get("model"),
            "files": files, "admit_tool": lambda tool: exchange("tool", tool)}
    if name == "forge" and files:
        scope = Path.cwd() / "snapshot"
        scope.mkdir()
        for filename, blob in files.items():
            (scope / filename).write_bytes(blob)
        args["workspace"] = str(scope)
    if name == "sentinel":
        args["specialist_tools"] = {key:frozenset(names) for key,names in grants.get("specialist_tools",{}).items()}
    if name == "muse" and grants.get("design_export"):
        args.update(artifact_store=DesignOutput(), project=req["task_id"],
                    permissions=frozenset(permissions | {"artifact_write"}))
    if name == "quantum" and grants.get("baseline") and files:
        resource = importlib.import_module("quantum.schemas").ResourceBudget
        args.update(permissions=frozenset(permissions | {"model_training"}),
                    budget=resource(max_workers=1,max_train_seconds=30,max_rows=5000,max_columns=40,
                                    max_candidates=2,max_search_iterations=0))
    if name == "oracle":
        args.update(max_tool_calls=grants["tool_calls"], search_limit=3, document_limit=4,
                    allow_query_export=grants["online"] or bool(grants["model"]))
        if grants["online"]:
            args["providers"] = (importlib.import_module("oracle.providers").Crossref(),)
    fields = {f.name for f in dataclasses.fields(context_type)}
    host = context_type(**{k: v for k, v in args.items() if k in fields})
    gateway = Gateway()
    gateway.reply_class = importlib.import_module(name + ".gateway").ModelReply
    result = await module.execute_task(req, host, gateway if grants["model"] else None)
    send("result", result.to_dict())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (ModuleNotFoundError, ImportError, importlib.metadata.PackageNotFoundError):
        send("error", "DEPENDENCY_MISSING")
    except Exception:
        send("error", "INITIALIZATION_FAILED")
