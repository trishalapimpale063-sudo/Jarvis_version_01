"""Adapter for an original typed question or this turn's microphone transcript."""
from .gateway import AutoLocalGateway, LocalGateway
from .router import EXPLICIT, Route, classify
from .runtime import coordinator
from .sdk import Limits
from .synthesis import answer


async def consult(text, cancel, *, agent=None, scope=None, desktop_checked=False, host=None):
    if not agent and not scope:
        from core.quick_answers import direct_study_answer
        direct = direct_study_answer(text)
        if direct:
            return direct
    if host is None:
        from .projects import command
        project = command(text, agent=agent, scope=scope)
        if project is not None:
            return project
    host = host or coordinator()
    if scope is not None and scope.online:
        from core import egress
        if egress.blocks_cloud():
            return "Local-only mode is on, so online research is switched off. Untick 'online' in the Command Center, or switch ai_mode to cloud."
    route = Route("C", (agent,), text) if agent else classify(text, desktop_checked=desktop_checked)
    if route.category == "clarify":
        return "What would you like " + (route.agents[0].upper() if route.agents else "JARVIS") + " to analyze?"
    if not route.agents:
        return None
    if not agent and not scope and not EXPLICIT.match(text.strip()) and all(
            host.registry.state(name) in {"UNAVAILABLE", "DISABLED"} for name in route.agents):
        return None
    gateways = {}
    for name in route.agents:
        model = host.registry.local_models.get(name)
        if model and not (scope and scope.files):
            gateways[name] = AutoLocalGateway(route.query, name) if model == AutoLocalGateway.assignment else LocalGateway(model)
    result = await host.run(route, scopes=[scope] if scope else (), limits=Limits(model_calls=2 if gateways else 0),
                            cancel=cancel, gateway=gateways)
    return answer(result)
