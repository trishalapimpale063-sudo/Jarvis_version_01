"""
actions/task_executor.py — Multi-Step Task Execution Tool for General Computer Use.

Exposes the General Task Execution Engine to Gemini:
- Executes multi-step workflows across Windows OS, File Explorer, browser, and email.
- Maintains execution context and variables across steps.
- Observes application state after each action.
- Recovers from failures using alternative strategies.
- Verifies final outcome and reports honest completion.
"""
from __future__ import annotations

import json
from typing import Any

from core.presentation import current_task_progress
from core.task_engine import get_task_engine


def _dispatch_tool(tool_name: str, parameters: dict[str, Any]) -> str:
    """Internal tool dispatcher for task execution engine."""
    name = tool_name.lower().strip()
    params = parameters or {}

    try:
        # Every registered tool goes through the one doorway, so permissions, audit and duplicate checks apply to task steps too.
        from core.tool_bus import BUS
        if BUS.action_registry is not None and BUS.has(name):
            return BUS.run(name, params)

        if name in ("file_controller", "find_file", "find_folder", "create_folder", "move_file", "copy_file", "rename_file", "open_file", "open_explorer", "list_drives"):
            from actions import file_controller
            if name == "file_controller":
                return file_controller.file_controller(params)
            elif name == "open_file":
                return file_controller.open_file(params.get("path", ""), params.get("name", ""))
            elif name == "open_explorer":
                return file_controller.open_explorer(params.get("path", "desktop"))
            elif name == "list_drives":
                return file_controller.list_drives()
            elif name == "find_file":
                return file_controller.find_files(
                    name=params.get("name", ""),
                    extension=params.get("extension", ""),
                    path=params.get("path", "home"),
                    item_type="file"
                )
            elif name == "find_folder":
                return file_controller.find_files(
                    name=params.get("name", ""),
                    path=params.get("path", "home"),
                    item_type="folder"
                )
            elif name == "create_folder":
                return file_controller.create_folder(params.get("path", ""), params.get("name", ""))
            elif name == "move_file":
                return file_controller.move_file(params.get("path", ""), destination=params.get("destination", ""))
            elif name == "copy_file":
                return file_controller.copy_file(params.get("path", ""), destination=params.get("destination", ""))
            elif name == "rename_file":
                return file_controller.rename_file(params.get("path", ""), new_name=params.get("new_name", ""))

        elif name in ("windows_control", "open_application", "switch_window", "get_active_window", "close_application", "click_ui_element", "handle_dialog"):
            from actions import windows_control
            if name == "windows_control":
                return windows_control.windows_control(params)
            elif name == "open_application":
                return windows_control.open_application(params.get("app_name", ""), params.get("path", ""))
            elif name == "switch_window":
                return windows_control.switch_window(params.get("title", ""))
            elif name == "get_active_window":
                return windows_control.get_active_window_info()
            elif name == "close_application":
                return windows_control.close_application(params.get("title", ""))
            elif name == "click_ui_element":
                return windows_control.click_ui_element(
                    element_name=params.get("element_name", ""),
                    control_type=params.get("control_type", ""),
                    window=params.get("window", "")
                )
            elif name == "handle_dialog":
                return windows_control.handle_dialog(params.get("dialog_action", "accept"), params.get("value", ""))

        elif name in ("browser_control", "navigate_browser", "search_web"):
            from actions import browser_control
            return browser_control.browser_control(params)

        elif name in ("email_control", "search_email", "open_email", "compose_email", "send_email"):
            from actions import email_control
            if name == "email_control":
                return email_control.email_control(params)
            elif name == "search_email":
                return email_control.search_email(query=params.get("query", ""), sender=params.get("sender", ""), subject=params.get("subject", ""))
            elif name == "open_email":
                return email_control.open_email(email_index_or_id=params.get("index", 1))
            elif name == "compose_email":
                return email_control.compose_email(to=params.get("to", ""), subject=params.get("subject", ""), body=params.get("body", ""))
            elif name == "send_email":
                return email_control.send_email(to=params.get("to", ""), subject=params.get("subject", ""), body=params.get("body", ""))

        elif name == "computer_control":
            from actions import computer_control
            return computer_control.computer_control(params)

        elif name == "computer_settings":
            from actions import computer_settings
            return computer_settings.computer_settings(params)

        elif name == "open_app":
            from actions import open_app
            return open_app.open_app(params)

        elif name == "send_message":
            from actions import send_message
            return send_message.send_message(params)

        try:                                  # new: every registered tool (play_media, search_files, ui_task ...)
            from core.tool_bus import BUS
            if BUS.has(name):
                return BUS.run(name, params)
        except Exception as _e:
            return f"Error executing tool '{name}': {_e}"
        return f"Tool '{name}' not found."

    except Exception as e:
        return f"Error executing tool '{name}': {e}"


def task_executor(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """Handler for multi-step workflow execution."""
    params = parameters or {}
    goal = params.get("goal", "")
    steps = params.get("steps", [])
    manage = str(params.get("manage") or "").lower().strip()
    if manage == "status" and not params.get("task_id"):
        return current_task_progress()
    engine = get_task_engine()

    if manage == "list":
        rows = engine.list_tasks()
        if not rows:
            return "No unfinished tasks are saved."
        return "Saved tasks:\n" + "\n".join(f"- {t['id']}: {t['goal'][:70]} ({t['done']}/{t['total']} steps done)" for t in rows)
    if manage == "status":
        t = engine.status(str(params.get("task_id") or ""))
        return json.dumps(t, ensure_ascii=False) if t else "There is no saved task with that id."
    if manage == "cancel":
        return "Stopping that task." if engine.cancel(str(params.get("task_id") or "")) else "There is no such task to cancel."
    if manage == "resume":
        return _report(engine.resume(str(params.get("task_id") or ""), runner=_dispatch_tool))

    if not steps:
        return "No steps provided for task execution."

    if player:
        player.write_log(f"[Task] Executing workflow: {goal[:40]}")
        engine.progress = lambda m: player.write_log(f"[Task] {m}")

    return _report(engine.run_workflow(steps=steps, goal=goal, runner=_dispatch_tool))


def _report(res: dict) -> str:
    status = res.get("status")
    if status == "CONFIRMATION_PENDING":
        return res.get("message", "Confirmation pending.")
    summary = res.get("summary", "")
    if status == "NEEDS_INPUT":
        return summary
    if res.get("completed"):
        return f"Task Succeeded: {summary}"
    if status == "PARTIAL":
        return f"Task Partial: {summary}"
    if status == "CANCELLED":
        return f"Stopped on request. {summary}"
    if status == "VERIFICATION_REQUIRED":
        return f"NOT VERIFIED: {summary}"
    return f"Task Incomplete: {summary}"


# ── Tool declaration auto-discovered by core/action_loader.py ───────────────
TOOL = {
    "name": "task_executor",
    "description": (
        "Executes multi-step computer tasks across Windows applications, File Explorer, browsers, and email. "
        "Each step is executed, observed, verified, and recovered if needed. "
        "For a progress update such as 'How is my task going?', use manage=status without a task_id or steps. "
        "Use for long sequences across different apps (e.g. find file -> extract info -> email it). Every step MUST carry its parameters. "
        "Do NOT use it for sending a message (send_message does that whole job in one call), playing music (play_media), or searching inside one app (ui_task)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "goal": {
                "type": "STRING",
                "description": "Clear description of the overall task goal"
            },
            "steps": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "step_id": {"type": "INTEGER", "description": "Step sequence number (1, 2, ...)"},
                        "description": {"type": "STRING", "description": "What this step does"},
                        "tool_name": {"type": "STRING", "description": "The control tool to invoke"},
                        "parameters": {
                            "type": "OBJECT",
                            "description": "The values this tool needs. A step without them is refused.",
                            "properties": {
                                "app_name": {"type": "STRING", "description": "open_app: the app"},
                                "goal": {"type": "STRING", "description": "ui_task: what should be true when finished"},
                                "app": {"type": "STRING", "description": "ui_task: the app to work in"},
                                "query": {"type": "STRING", "description": "play_media / search_files: what to find"},
                                "platform": {"type": "STRING", "description": "play_media / send_message: spotify, youtube, WhatsApp …"},
                                "where": {"type": "STRING", "description": "play_media: app, chrome, edge …"},
                                "receiver": {"type": "STRING", "description": "send_message: the person"},
                                "message_text": {"type": "STRING", "description": "send_message: the words"},
                                "path": {"type": "STRING", "description": "file tools: a path"},
                                "name": {"type": "STRING", "description": "file tools: a name"},
                                "destination": {"type": "STRING", "description": "file tools: where to"},
                                "action": {"type": "STRING", "description": "the tool's action name"},
                                "target": {"type": "STRING", "description": "windows_control: the window or element"},
                                "text": {"type": "STRING", "description": "text to type"},
                                "keys": {"type": "STRING", "description": "keys to press"},
                                "value": {"type": "STRING", "description": "a value"},
                            },
                        },
                        "expected_window": {"type": "STRING", "description": "Optional window title expected after this step"},
                        "expected_file": {"type": "STRING", "description": "Optional file path expected to exist after this step"},
                        "expected_url": {"type": "STRING", "description": "Optional text the browser's address must contain after this step"},
                        "requires_confirmation": {"type": "BOOLEAN", "description": "True if step performs external consequential action"},
                        "depends_on": {"type": "ARRAY", "items": {"type": "INTEGER"}, "description": "Step numbers that must succeed first. Leave out on every step for a plain sequence."},
                        "condition": {"type": "OBJECT", "description": "Run only if an earlier step's output matches", "properties": {
                            "step": {"type": "INTEGER"}, "contains": {"type": "STRING"}, "not_contains": {"type": "STRING"}}},
                        "on_failure": {"type": "STRING", "description": "stop (default) or continue"},
                    },
                    "required": ["tool_name", "description"]
                },
                "description": "Ordered list of action steps. A step can use an earlier step's output by writing {step_1} in a parameter."
            },
            "manage": {"type": "STRING", "description": "Instead of running steps: list | status | cancel | resume a saved task"},
            "task_id": {"type": "STRING", "description": "Saved task ID for cancel or resume. For status, omit to report current workflow progress or supply an ID to look up that saved task."},
        },
        "required": []
    },
    "handler": task_executor,
}

