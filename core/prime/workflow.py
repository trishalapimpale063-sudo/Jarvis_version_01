"""Approved read-only reviews of a CHRONOS proposal on the existing desktop task engine."""
import asyncio
import threading
import uuid

from .registry import VERSIONS
from .router import Route
from .sdk import Limits


def review_steps(proposal):
    from core.task_engine import TaskStep, graph_problem
    if not isinstance(proposal, dict) or not isinstance(proposal.get("steps"), list) or not 1 <= len(proposal["steps"]) <= 12:
        raise ValueError("Select a proposal with 1–12 review stages.")
    steps, objectives = [], {}
    for row in proposal["steps"]:
        ident, agent = row["step_id"], row["specialist"]
        title = row["description"]
        if (agent not in VERSIONS or not isinstance(title, str) or not 0 < len(title.strip()) <= 1000
                or row.get("condition") or row.get("optional_dependencies") or row.get("permissions")
                or not isinstance(row.get("depends_on"), list) or not isinstance(row.get("acceptance_criteria"), list)):
            raise ValueError("This stage needs a separate authorized workflow.")
        objectives[ident] = (agent, title)
        steps.append(TaskStep(ident, "Collect " + agent.upper() + " review", "prime_review",
                              {"stage": ident}, depends_on=row["depends_on"], retries=0))
    problem = graph_problem(steps)
    if problem:
        raise ValueError(problem)
    return steps, objectives


def save_skill_draft(proposal, objective, task_id, store=None):
    from core.skills.schema import Skill, Step, validate
    from core.skills.store import SkillStore
    steps, _ = review_steps(proposal)
    skill = Skill(id="prime_" + uuid.uuid4().hex[:12], name=("Review " + objective)[:90],
                  purpose=objective, source="CHRONOS task " + task_id, expected_result="Verified specialist receipts",
                  steps=[Step(1, "specialist_reviews", description="Collect local analytical reviews",
                              args={"proposal": proposal, "objective": objective})],
                  notes=["Local analysis only. Each execution requires valid specialist receipts.",
                         *[s.description for s in steps]])
    problems = validate(skill)
    if problems:
        raise ValueError(" ".join(problems))
    return (store or SkillStore()).save_draft(skill)


async def run_reviews(host, proposal, objective, cancel=None, limits=None):
    from core.task_engine import get_task_engine
    from .runtime import Budget
    steps, objectives = review_steps(proposal)
    cancel = cancel or threading.Event()
    limits = limits or Limits(activations=min(len(steps), 10), model_calls=0, seconds=90)
    budget = Budget(limits, cancel)
    loop = asyncio.get_running_loop()
    engine = get_task_engine()
    parent = uuid.uuid4().hex[:12]
    results = {}
    host.activity.add(parent, "approved_reviews", "chronos", count=len(steps))

    async def collect(ident):
        budget.check()
        agent, title = objectives[ident]
        question = ("Review this proposed stage: " + title + ". Original objective: " + objective)[:8000]
        result = await host.run(Route("C", (agent,), question), cancel=cancel, limits=limits, _budget=budget)
        results[ident] = result
        if result["status"] != "completed":
            return "Failed to verify a complete specialist review. See the specialist findings."
        return "Received validated specialist review " + result["task_id"] + "."

    def runner(tool, args):
        if tool != "prime_review" or set(args) != {"stage"} or args["stage"] not in objectives:
            raise ValueError("Unapproved stage binding")
        return asyncio.run_coroutine_threadsafe(collect(args["stage"]), loop).result(timeout=limits.seconds + 1)

    task = asyncio.create_task(asyncio.to_thread(engine.run_workflow, steps, "Collect approved specialist reviews",
                                                 runner, parent))
    try:
        while not task.done():
            if cancel.is_set() or loop.time() >= budget.deadline:
                cancel.set()
                engine.cancel(parent)
            await asyncio.wait({task}, timeout=.05)
        receipt = await task
    finally:
        if not task.done():
            cancel.set()
            engine.cancel(parent)
            await asyncio.shield(task)
    host.activity.add(parent, "reviews_finished", "chronos", status=receipt["status"], usage=budget.usage())
    return {"task_id": parent, "status": receipt["status"], "stages": results, "usage": budget.usage()}
