"""
core/permissions.py — how much a tool call can hurt, decided from the call itself.

  LEVEL 1  reads, searches, opens things.
  LEVEL 2  changes things that can be changed back (files go to the Recycle Bin and onto the undo stack).
  LEVEL 3  leaves the computer or cannot be taken back. A person must confirm.

The level comes from this table and the real arguments, never from anything the model says about the call.
A tool listed in SELF_GATED already calls core/confirm.py itself, so the runtime must not ask a second time.
"""
from __future__ import annotations

import enum
import re


class Level(enum.IntEnum):
    LOW = 1
    MODIFY = 2
    EXTERNAL = 3


_TOOL_LEVEL = {
    "consult_specialists": 1,  # voice transcript only, local analytical grants
    "prime_review": 1,  # task-local callback for an approved analytical plan
    # Level 1
    "system_status": 1, "screen_process": 1, "observe_screen": 1, "recall_memory": 1, "web_search": 1, "weather_report": 1,
    "flight_finder": 1, "search_files": 1, "open_found_file": 1, "find_file": 1, "find_folder": 1, "open_file": 1, "open_app": 1,
    "open_application": 1, "switch_window": 1, "get_active_window": 1, "answer_question": 1, "close_answer_box": 1, "close_camera": 1,
    "search_email": 1, "open_email": 1, "inspect_page": 1, "navigate_browser": 1, "play_media": 1, "youtube_video": 1, "scroll": 1,
    "task_executor": 1,                      # every step inside it is judged on its own
    "mute_assistant": 1, "shutdown_jarvis": 1,   # stop listening / close JARVIS itself: nothing on the PC changes
    # Level 2
    "save_memory": 2, "manage_memory": 2, "manage_schedule": 2, "reminder": 2, "manage_monitor": 2, "undo": 2, "compose_email": 2,
    "file_controller": 2, "create_folder": 2, "move_file": 2, "rename_file": 2, "file_processor": 2, "computer_control": 2,
    "windows_control": 2, "desktop_control": 2, "computer_settings": 2, "code_helper": 2, "dev_agent": 2, "code_workspace": 2,
    "game_updater": 2, "ui_task": 2, "click_element": 2, "type_text": 2, "press_key": 2, "click_browser_element": 2,
    "fill_browser_field": 2, "browser_control": 1,
    "air_cursor": 2,                         # hands the mouse to hand gestures; stoppable at once (Ctrl+Alt+X, voice, UI)
    "desktop_skill": 2,                      # learned skills drive apps; one with an irreversible step asks first (core/skills)
    # Level 3
    "send_message": 3, "send_email": 3,
}

_READ_ACTIONS = {
    "file_controller": {"list", "read", "find", "info", "disk", "disk_usage", "drives", "list_drives", "largest", "open", "open_explorer"},
    "windows_control": {"get_active_window", "list_windows", "switch_window", "open_application", "find_window"},
    "email_control": {"open_inbox", "inbox", "open_email_client", "search_email", "search", "find_email", "open_email", "read_email",
                      "view_email", "inspect_email"},
    "desktop_control": {"list", "stats"},
    "desktop_skill": {"discover", "list", "review", "status", "teach_start", "teach_anyway", "teach_stop", "teach_cancel"},
    "game_updater": {"list", "download_status", "schedule_status"},
    "code_helper": {"explain"},
}
_BROWSER_READ = {"go_to", "search", "new_tab", "get_text", "get_url", "inspect", "inspect_page", "scroll", "back", "forward", "reload",
                 "list_browsers", "switch", "tabs", "switch_tab", "page_state", "wait_for", "extract_links", "close_tab"}
_IRREVERSIBLE_SETTINGS = {"restart", "shutdown", "toggle_wifi"}
_EMAIL_SEND = {"send_email", "send"}

CONSEQUENTIAL = re.compile(
    r"\b(buy|purchase|pay|payment|place\s+(?:the\s+|my\s+|an?\s+)?order|check\s*out|send|post|publish|tweet|submit|delete|remove|erase|"
    r"unsubscribe|sign\s*out|log\s*out|uninstall|transfer|withdraw|deactivate|confirm\s+(?:order|payment|purchase))\b", re.I)
_HARMLESS_GOAL = re.compile(r"^\s*(?:please\s+)?(?:search|look\s+(?:up|for)|find|scroll|read|show|open)\b", re.I)

# Tools whose own code already calls core/confirm.py for the Level 3 case (at the moment the risky part is about to
# happen, when the exact file or the generated steps are known and can be shown).
SELF_GATED = {"send_message", "send_email", "email_control", "computer_settings", "code_helper", "desktop_control", "dev_agent", "file_processor",
              "desktop_skill"}
_DESKTOP_FIXED = {"wallpaper", "wallpaper_url", "current_wallpaper", "organize", "clean", "list", "stats"}

# A tool that resolves a missing "required" argument itself, so an absent value is not a mistake.
_DEFAULTED_ARGS = {"send_message": {"platform"}}


def consequential(text: str) -> bool:
    return bool(CONSEQUENTIAL.search(text or ""))


def _action(args: dict) -> str:
    return str(args.get("action") or "").lower().strip()


def _connector_level(tool: str):
    """Service connectors and MCP servers (integrations/) declare each tool's level themselves."""
    try:
        from integrations.integration_registry import existing
        reg = existing()
        return reg.level_of(tool) if reg is not None else None
    except Exception:
        return None


def classify(tool: str, args: dict | None = None) -> tuple[Level, str]:
    """-> (level, reason a person would understand)"""
    args = args or {}
    if tool not in _TOOL_LEVEL:
        lvl = _connector_level(tool)
        if lvl is not None:
            return Level(lvl), {1: "only reads", 2: "changes something that can be changed back", 3: "leaves this computer or cannot be undone"}[lvl]
    action = _action(args)
    if tool == "email_control":
        if action in _EMAIL_SEND:
            return Level.EXTERNAL, "sends an email"
        return (Level.LOW, "reads email") if action in _READ_ACTIONS["email_control"] else (Level.MODIFY, "prepares an email draft")
    if tool == "computer_settings" and action.replace(" ", "_") in _IRREVERSIBLE_SETTINGS:
        return Level.EXTERNAL, f"{action} affects the whole computer"
    if tool == "game_updater" and str(args.get("shutdown_when_done", "")).lower() == "true":
        return Level.EXTERNAL, "shuts the computer down afterwards"
    if tool in ("browser_control", "click_browser_element"):
        label = " ".join(str(args.get(k) or "") for k in ("text", "description", "selector"))
        clicking = tool == "click_browser_element" or action in ("click", "smart_click")
        if clicking and consequential(label):
            return Level.EXTERNAL, f"clicks '{label.strip()[:60]}' on a website"
        if tool == "browser_control" and action in _BROWSER_READ:
            return Level.LOW, "only looks or navigates"
        return Level.MODIFY, "changes something on a page"
    if tool in ("ui_task", "click_element"):
        goal = str(args.get("goal") or args.get("target") or args.get("description") or args.get("text") or "")
        if consequential(goal) and not _HARMLESS_GOAL.search(goal):
            return Level.EXTERNAL, f"'{goal[:70]}' may act outside this computer or be permanent"
        return Level.MODIFY, "operates an app"
    if tool == "code_helper" and action in ("run", "build", "auto", ""):
        return Level.EXTERNAL, "may run code on this computer"
    if tool == "file_processor" and action == "run":
        return Level.EXTERNAL, "runs a program on this computer"
    if tool == "desktop_control" and (action == "task" or args.get("task") or action not in _DESKTOP_FIXED):
        return Level.EXTERNAL, "runs steps written by an AI model"
    if action and action in _READ_ACTIONS.get(tool, ()):
        return Level.LOW, "only reads"
    n = _TOOL_LEVEL.get(tool, 2)
    return Level(n), {1: "only reads or opens", 2: "changes something that can be changed back", 3: "leaves this computer"}[n]


def needs_runtime_gate(tool: str, args: dict | None = None) -> bool:
    level, _ = classify(tool, args)
    if level == Level.EXTERNAL and tool not in _TOOL_LEVEL and _connector_level(tool) is not None:
        return False                     # a connector asks the user itself, always (integrations/base_connector.py)
    return level == Level.EXTERNAL and tool not in SELF_GATED


def missing_required(tool: str, declared_required: list[str] | None, args: dict) -> list[str]:
    allowed = _DEFAULTED_ARGS.get(tool, set())
    out = []
    for k in declared_required or []:
        v = args.get(k)
        if k not in allowed and (v is None or (isinstance(v, str) and not v.strip())):
            out.append(k)
    return out
