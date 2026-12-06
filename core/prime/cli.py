"""python -m core.prime.cli --help"""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from .gateway import AutoLocalGateway, DesktopGateway, FixtureGateway, LocalGateway, OmniGateway
from .registry import VERSIONS
from .router import Route, classify
from .runtime import Coordinator, snapshot
from .sdk import AgentContext, Limits
from .synthesis import answer


def main(argv=None):
    parser = argparse.ArgumentParser(description="JARVIS Prime local integration diagnostics")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    health = sub.add_parser("health")
    health.add_argument("agent", choices=(*VERSIONS, "all"))
    route = sub.add_parser("route")
    route.add_argument("question")
    ask = sub.add_parser("ask")
    ask.add_argument("question")
    ask.add_argument("--agent", choices=VERSIONS)
    ask.add_argument("--file", type=Path, help="Share one local text snapshot with the explicitly selected specialist")
    ask.add_argument("--online", action="store_true", help="Send the research question to Crossref through ORACLE")
    ask.add_argument("--json", action="store_true")
    ask.add_argument("--tools", type=int, default=56)
    ask.add_argument("--seconds", type=float, default=45)
    models = ask.add_mutually_exclusive_group()
    models.add_argument("--model", help="Exact deployment ID for the selected provider")
    models.add_argument("--local-model", help="Installed model served on the loopback Ollama endpoint")
    models.add_argument("--auto-local", action="store_true", help="Select an installed local model by task and advertised capabilities")
    models.add_argument("--mock-reply", type=Path, help="Replay one ModelReply JSON file for diagnostics")
    ask.add_argument("--provider", choices=("omniroute", "openai", "deepseek"), default="omniroute")
    ask.add_argument("--input-price", type=float, help="Authorized USD per million input tokens")
    ask.add_argument("--output-price", type=float, help="Authorized USD per million output tokens")
    ask.add_argument("--dollars", type=float, default=0)
    ask.add_argument("--model-calls", type=int, default=2)
    args = parser.parse_args(argv)
    from core import egress
    egress.install()                       # local_only (ai_mode) applies to diagnostics too
    host = Coordinator()
    if args.cmd == "list":
        print(json.dumps({a: host.registry.state(a) for a in VERSIONS}, indent=2))
        return 0
    if args.cmd == "health":
        async def check():
            return {a: await host.health(a) for a in (VERSIONS if args.agent == "all" else (args.agent,))}
        states = asyncio.run(check())
        print(json.dumps(states, indent=2))
        return int(any(s != "AVAILABLE" for s in states.values()))
    selected = classify(args.question)
    if args.cmd == "route":
        print(json.dumps(selected.__dict__))
        return 0
    if args.agent:
        selected = Route("C", (args.agent,), args.question)
    if not selected.agents or not selected.query:
        parser.error("Use desktop chat for direct requests or supply --agent with an objective.")
    scopes = []
    if args.file:
        if not args.agent or args.file.is_symlink() or not args.file.is_file():
            parser.error("Select one specialist and a regular file.")
        with args.file.open("rb") as f:
            scopes.append(snapshot(args.agent, args.file.name, f.read(240001)))
    if args.online and egress.blocks_cloud():
        print("Local-only mode is on, so online research is switched off. Switch ai_mode to cloud to use --online.", file=sys.stderr)
        return 2
    if args.online:
        scopes.append(AgentContext("oracle", online=True))
    gateway = None
    if args.mock_reply:
        gateway = FixtureGateway(json.loads(args.mock_reply.read_text(encoding="utf-8")))
    elif args.auto_local:
        gateway = {name: AutoLocalGateway(selected.query, name) for name in selected.agents}
    elif args.local_model:
        import requests
        try:
            installed = LocalGateway.installed()
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as exc:
            # Fail closed: no traceback, no other provider. Same exit code as a run that could not complete.
            print(f"Local model service unavailable at 127.0.0.1:11434 ({type(exc).__name__}). Start Ollama, "
                  "use --auto-local, or run without a model for deterministic tools.", file=sys.stderr)
            return 2
        if args.model or args.local_model not in installed:
            parser.error("Select one installed local model")
        gateway = LocalGateway(args.local_model)
    elif args.model:
        if args.input_price is None or args.output_price is None:
            parser.error("Live calls require both token prices, including zero for a verified free deployment.")
        gateway = (OmniGateway(args.model, args.input_price, args.output_price) if args.provider == "omniroute" else
                   DesktopGateway(args.provider, args.model, args.input_price, args.output_price))
    limits = Limits(tool_calls=args.tools, seconds=args.seconds, model_calls=args.model_calls if gateway else 0,
                    dollars=args.dollars)
    result = asyncio.run(host.run(selected, scopes=scopes, limits=limits, gateway=gateway))
    print(json.dumps(result, indent=2) if args.json else answer(result))
    return 0 if result["status"] == "completed" else 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
