"""
actions/screen_agent.py — two tools that make JARVIS genuinely useful on screen.

answer_question : "answer this question on my screen" / any question that needs real thinking.
                  Reads the screen (high-res), solves with the strong text brain (DeepSeek / OpenAI /
                  Gemini) and shows the WRITTEN answer in a small floating box over the user's window
                  — not the whole JARVIS window — while the voice reads a short summary.

ui_task         : "search for X in this app", "click the Play button" … a see → act → verify loop that
                  only reports success when a fresh screenshot shows the goal reached.
"""
from __future__ import annotations

from core import ui_agent, vision
from core import llm_router as router
from core.tool_bus import BUS


def _capture_hooks(player):
    hide = getattr(player, "hide_for_capture", None)
    show = getattr(player, "restore_after_capture", None)
    return (hide if callable(hide) else None), (show if callable(show) else None)


def _brain(player):
    if BUS.brain is not None:
        return BUS.brain
    from core.brain import Brain
    BUS.brain = Brain(bus=BUS, ui=player)
    return BUS.brain


def screen_prompt(focus: str, title: str, ocr: str) -> str:
    """One request that both finds the question in the screenshot and answers it, so the user waits for one reply, not two."""
    which = f'The user means this one: "{focus}". ' if focus else "If several questions are visible, take the one in focus or the first unanswered one. "
    return (f"The attached screenshot shows the window '{title}' that the user is studying. {which}"
            "Find that question in the screenshot, including all its options, given data and code. Begin your reply with the question "
            "on one line, written as **Q:** followed by its text, then answer it. If no such question is visible, say so in one short "
            "sentence and ask the user to scroll to it."
            + (f"\n\nText read from the window, to help with small print. It may contain errors, so trust the screenshot for maths and diagrams:\n{ocr[:6000]}" if ocr else ""))


def _read_question(focus: str) -> tuple[str, list | None, str, str]:
    """Look at the user's window. -> (request for the solver, images, the same request as text only, problem or '')"""
    from core import screen_reader as sr
    if sr.is_locked():
        return "", None, "", "The PC is locked, so I can't see the question."
    view = sr.perceive(accurate=True)
    if view.image is None:
        return "", None, "", "I can't find an open window to read."
    ocr = view.text()
    shot = vision.shot_from_image(view.image, view.left, view.top, title=view.title, process=view.process, max_edge=2200, quality=92,
                                  lossless=True)
    plain = ((f"The user is asking about this: \"{focus}\".\n" if focus else "Find the question the user is working on and answer it.\n")
             + f"Exact text visible in the window '{view.title}':\n{ocr}")
    return screen_prompt(focus, view.title, ocr), [shot.as_image()], plain, ""


def answer_question(parameters=None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    question = str(p.get("question") or "").strip()
    source = str(p.get("source") or ("voice" if question else "screen")).lower()
    detail = str(p.get("detail") or "normal").lower()
    hint = str(p.get("which") or "").strip()
    brain = _brain(player)
    shown = question
    try:
        if source == "screen":
            brain.popup_notice("Reading your screen…", title="Answer")
            shown = " - ".join(x for x in (hint, question) if x)
            prompt, images, question, problem = _read_question(shown)
            if problem:
                brain.popup_finish(problem)
                return problem
            out = brain.solve(prompt, images=images, detail=detail, speak=False, display=shown, plain=question)
        elif not question:
            return "Tell me the question you want answered."
        else:
            out = brain.solve(question, detail=detail, speak=False)
    except Exception as e:
        print(f"[answer_question] {type(e).__name__}: {e}")
        return f"I could not answer that: {type(e).__name__}: {e}"
    if not out.get("provider"):
        # Every written-answer model failed. The live voice model can still think: what it says appears in the box.
        BUS.mirror_next_reply("Answer", shown[:300])
        return ("[SCREEN_READ] My written-answer models are unavailable right now, so answer this yourself, clearly and correctly. "
                "Your spoken words are being written into the small box on the user's screen as you talk.\n" + question[:4500])
    return ("[SPEAK_THIS] The full written answer is now on the user's screen in a small box"
            f" (solved with {out['provider']}). Say this short version in the user's language, warmly, and add nothing else: "
            f"\"{out['spoken']}\"")


def ui_task(parameters=None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    goal = str(p.get("goal") or "").strip()
    if not goal:
        return "No goal given."
    hide, show = _capture_hooks(player)

    def _status(msg: str) -> None:
        if player is not None and hasattr(player, "write_log"):
            try:
                player.write_log(f"SYS: {msg}")
            except Exception:
                pass
    try:
        res = ui_agent.run_goal(goal, app=str(p.get("app") or ""), max_steps=int(p.get("max_steps") or 10),
                                hide_own=hide, show_own=show, status=_status)
    except router.NoProviderError as e:
        return f"I can't see the screen without a vision key: {e}"
    except Exception as e:
        print(f"[ui_task] {type(e).__name__}: {e}")
        return f"The on-screen task crashed: {type(e).__name__}: {e}"
    head = "VERIFIED" if res["ok"] else "NOT VERIFIED"
    return (f"{head} after {res['steps']} step(s): {res['summary']}"
            + ("" if res["ok"] else " Tell the user honestly that it was not confirmed on screen; do not claim success."))


def close_answer_box(parameters=None, response=None, player=None, session_memory=None) -> str:
    fn = getattr(player, "ui_event", None)
    if callable(fn):
        fn({"type": "popups_close"})
    return "Closed the answer box."


TOOLS = [
    {
        "name": "close_answer_box",
        "description": "Closes the small floating answer / file-choice box on the user's screen. Use for 'close that', 'hide the answer', 'close the box'.",
        "parameters": {"type": "OBJECT", "properties": {}},
        "handler": close_answer_box,
    },
    {
        "name": "answer_question",
        "description": (
            "Answers a question that needs real thinking and shows the WRITTEN answer in a small popup box over the user's "
            "current window (the voice then speaks only a short summary). Use when the user says 'answer this question on my "
            "screen', 'solve this', 'what is the answer', 'look at my screen and answer', or asks homework / maths / science / "
            "coding / essay / quiz / exam questions. source=screen reads the question from the screen (default when the user "
            "points at the screen); source=voice answers the question they just said (put it in `question`). ALWAYS use this "
            "instead of answering hard questions from memory."),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "question": {"type": "STRING", "description": "The user's question. With source=screen, preserve their instructions here too (language, question number, answer length or explanation style). The question itself is read from the screen."},
                "source": {"type": "STRING", "description": "screen | voice. Default: screen when no question text is given."},
                "which": {"type": "STRING", "description": "If several questions are on screen: which one ('question 3', 'the last one', 'the chemistry one')."},
                "detail": {"type": "STRING", "description": "short | normal | detailed (default normal)."},
            },
            "required": [],
        },
        "handler": answer_question,
    },
    {
        "name": "ui_task",
        "description": (
            "Operates the app currently on screen by LOOKING at it: finds the right control, clicks/types, and checks a fresh "
            "screenshot to confirm the goal was reached. Use for 'search for X in this app / site', 'click the Play button', "
            "'scroll to the comments', 'fill in this field', and any in-app step no other tool covers. Returns VERIFIED only when "
            "the screen shows the goal done — otherwise NOT VERIFIED, and you must say so honestly."),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING", "description": "What should be true when finished, e.g. \"search results for 'lofi beats' are showing in YouTube\"."},
                "app": {"type": "STRING", "description": "Optional window/app name to bring to the front first (e.g. 'Spotify', 'Chrome')."},
                "max_steps": {"type": "INTEGER", "description": "Max actions to try (default 10)."},
            },
            "required": ["goal"],
        },
        "handler": ui_task,
    },
]
