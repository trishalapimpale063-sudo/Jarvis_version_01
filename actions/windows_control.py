"""
actions/windows_control.py — Reusable Native Windows Operating System Control & UI Automation.

Capabilities:
- Open and close applications with process readiness verification.
- Switch between windows and bring target apps to foreground reliably.
- Minimize, maximize, restore, and snap windows.
- Interact with native menus, dialogs, buttons, and input fields via UI Automation.
- Handle confirmation popups and file selection dialogs without blind clicks.
- Observe window controls and read text from visible UI trees.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from core import computer_observer

try:
    import pyautogui
    _PYAUTOGUI = True
except ImportError:
    _PYAUTOGUI = False


def open_application(app_name: str, path: str = "", wait_ready: bool = True) -> str:
    """Opens a Windows application, executable, or document and waits for readiness."""
    if not app_name and not path:
        return "Please specify an application name or file path."

    app_target = (path or app_name).strip()

    # Check if target is a file with associated app
    p = Path(app_target).expanduser()
    if p.exists() and p.is_file():
        try:
            os.startfile(str(p))
            if wait_ready:
                time.sleep(1.0)
            return f"Opened file '{p.name}' with its associated application."
        except Exception as e:
            return f"Could not open file '{app_target}': {e}"

    # One launcher for the whole app: the installed-app index, which confirms the window really appeared.
    from actions import open_app
    return open_app.open_app({"app_name": app_name})


def close_application(title_or_name: str, force: bool = False) -> str:
    """Closes an application gracefully or terminates its process."""
    if not title_or_name:
        return "Please specify a window title or application name to close."

    w = computer_observer.find_window(title_or_name)
    if not w:
        return f"No open window found matching '{title_or_name}'."

    if force:
        try:
            import psutil
            p = psutil.Process(w.pid)
            p.terminate()
            p.wait(timeout=3)
            return f"Terminated process '{w.process_name}' (PID {w.pid})."
        except Exception as e:
            return f"Failed to terminate '{w.process_name}': {e}"

    # Graceful WM_CLOSE
    try:
        import win32con
        import win32gui
        win32gui.PostMessage(w.hwnd, win32con.WM_CLOSE, 0, 0)
        time.sleep(0.5)
        if computer_observer.wait_for_window_close(w.hwnd, timeout=3.0):
            return f"Closed '{w.title}' [{w.process_name}]."
        return f"Close signal sent to '{w.title}'."
    except Exception as e:
        return f"Error closing '{title_or_name}': {e}"


def switch_window(title_or_name: str) -> str:
    """Switches focus to an open window."""
    w = computer_observer.find_window(title_or_name)
    if not w:
        return f"Window matching '{title_or_name}' not found."

    ok = computer_observer.activate_window(w.hwnd)
    if not ok:
        # Windows often refuses a plain foreground request from a background program, and a minimized Store app
        # (Calculator, WhatsApp) needs a second push after it is restored. app_driver.front retries the ways that work.
        try:
            from core import app_driver
            ok = app_driver.front(w.hwnd)
        except Exception as e:
            print(f"[WindowsControl] foreground retry failed: {e}")
    if ok:
        return f"Switched to '{w.title}'."
    return f"Found '{w.title}' but could not bring to foreground."


def get_active_window_info() -> str:
    """Returns details about the currently active foreground window."""
    w = computer_observer.get_active_window()
    if not w:
        return "No active window detected."
    state = "Maximized" if w.is_maximized else ("Minimized" if w.is_minimized else "Normal")
    return (
        f"Active Window:\n"
        f"  Title: {w.title}\n"
        f"  Application: {w.process_name} (PID: {w.pid})\n"
        f"  Class: {w.class_name}\n"
        f"  State: {state}\n"
        f"  Bounds: {w.rect[0]},{w.rect[1]} to {w.rect[2]},{w.rect[3]}"
    )


def list_open_windows() -> str:
    """Lists all open visible desktop application windows."""
    windows = computer_observer.list_windows(visible_only=True)
    if not windows:
        return "No visible application windows found."

    lines = ["Open Windows:"]
    for idx, w in enumerate(windows, 1):
        lines.append(f"  {idx}. [{w.process_name}] {w.title}")
    return "\n".join(lines)


def set_window_state(action: str, title: str = "") -> str:
    """Minimizes, maximizes, restores, or snaps windows."""
    target_w = computer_observer.find_window(title) if title else computer_observer.get_active_window()
    if not target_w:
        return f"Target window '{title}' not found."

    hwnd = target_w.hwnd
    act = action.lower().strip()

    try:
        import win32con
        import win32gui
        computer_observer.activate_window(hwnd)

        def placed(want: int) -> bool:
            """Ask Windows what state the window is really in, a moment after the request."""
            time.sleep(0.15)
            try:
                return win32gui.GetWindowPlacement(hwnd)[1] == want
            except Exception:
                return False

        if act == "maximize":
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
            if placed(win32con.SW_SHOWMAXIMIZED):
                return f"Maximized '{target_w.title}'."
            return f"NOT VERIFIED: I asked '{target_w.title}' to maximize, but it did not (some windows have a fixed size)."
        elif act == "minimize":
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            if placed(win32con.SW_SHOWMINIMIZED):
                return f"Minimized '{target_w.title}'."
            return f"NOT VERIFIED: I asked '{target_w.title}' to minimize, but it is still showing."
        elif act in ("restore", "normal"):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if placed(win32con.SW_SHOWNORMAL):
                return f"Restored '{target_w.title}' to normal size."
            return f"NOT VERIFIED: I asked '{target_w.title}' to restore, but its state did not change."
        elif act == "snap_left":
            if _PYAUTOGUI:
                pyautogui.hotkey("win", "left")
                return f"Snapped '{target_w.title}' to left half of screen."
        elif act == "snap_right":
            if _PYAUTOGUI:
                pyautogui.hotkey("win", "right")
                return f"Snapped '{target_w.title}' to right half of screen."

        return f"Unknown window state action: '{action}'."
    except Exception as e:
        return f"Window state failed ({action}): {e}"


def click_ui_element(
    element_name: str = "",
    control_type: str = "",
    window: str = "",
) -> str:
    """Finds and clicks a UI control (button, tab, menu, checkbox) in a window via UI Automation."""
    target_w = computer_observer.find_window(window) if window else computer_observer.get_active_window()
    if not target_w:
        return "No target window found to locate UI element."

    computer_observer.activate_window(target_w.hwnd)
    time.sleep(0.2)

    control = computer_observer.find_control(
        target_window=target_w.hwnd,
        name=element_name,
        control_type=control_type,
    )

    if not control:
        return f"UI element '{element_name or control_type}' not found in '{target_w.title}'."

    center = control.get("center")
    if center and _PYAUTOGUI:
        pyautogui.click(center[0], center[1])
        return f"Clicked UI element '{control.get('text') or element_name}' [{control.get('control_type')}] at {center}."

    return f"Located element '{control.get('text')}' but could not simulate click."


def handle_dialog(action: str = "accept", value: str = "", title: str = "") -> str:
    """Interacts with open confirmation dialogs, error popups, or file pickers."""
    dialog = computer_observer.detect_dialog_or_error()
    if not dialog:
        return "No open dialog or confirmation popup detected."

    d_hwnd = dialog.get("hwnd", 0)
    computer_observer.activate_window(d_hwnd)
    time.sleep(0.2)

    act = action.lower().strip()
    buttons = dialog.get("buttons", [])

    if act in ("accept", "confirm", "ok", "yes"):
        target_btn = None
        for b in buttons:
            if b.lower() in ("ok", "yes", "save", "open", "confirm", "allow", "continue"):
                target_btn = b
                break
        if target_btn:
            return click_ui_element(element_name=target_btn, window=dialog.get("title", ""))
        elif _PYAUTOGUI:
            pyautogui.press("enter")
            return f"Accepted dialog '{dialog.get('title')}' with Enter key."

    elif act in ("dismiss", "cancel", "no"):
        target_btn = None
        for b in buttons:
            if b.lower() in ("cancel", "no", "abort", "close", "dismiss"):
                target_btn = b
                break
        if target_btn:
            return click_ui_element(element_name=target_btn, window=dialog.get("title", ""))
        elif _PYAUTOGUI:
            pyautogui.press("escape")
            return f"Dismissed dialog '{dialog.get('title')}' with Escape key."

    elif act == "choose_file" and value:
        # File dialog: type the path into the edit field and press Enter
        if _PYAUTOGUI:
            import pyperclip
            pyperclip.copy(value)
            time.sleep(0.1)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.2)
            pyautogui.press("enter")
            return f"Provided file path '{value}' to dialog and confirmed."

    return f"Handled dialog '{dialog.get('title')}'."


def observe_window_controls(window: str = "") -> str:
    """Lists interactive elements and controls in the specified or active window."""
    target_w = computer_observer.find_window(window) if window else computer_observer.get_active_window()
    if not target_w:
        return "No window found to observe."

    controls = computer_observer.inspect_window_controls(target_w.hwnd, max_elements=30)
    if not controls:
        return f"No accessible UI controls detected in '{target_w.title}'."

    lines = [f"Controls in '{target_w.title}':"]
    for c in controls:
        txt = c.get("text")
        ctype = c.get("control_type")
        if txt or ctype != "control":
            lines.append(f"  • [{ctype}] '{txt}' (center: {c.get('center')})")
    return "\n".join(lines[:20])


def windows_control(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """Unified handler for Windows OS and native application control."""
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    target = params.get("target") or params.get("title") or params.get("app_name") or ""
    value = params.get("value") or params.get("text") or params.get("path") or ""

    if player:
        player.write_log(f"[win] {action} {target or value}")

    try:
        if action in ("open_app", "open_application", "launch"):
            return open_application(app_name=target, path=value)

        elif action in ("close_app", "close_application", "close"):
            return close_application(title_or_name=target, force=params.get("force", False))

        elif action in ("switch_window", "focus_window", "switch"):
            return switch_window(title_or_name=target)

        elif action in ("get_active_window", "active_window"):
            return get_active_window_info()

        elif action in ("list_windows", "list_apps"):
            return list_open_windows()

        elif action in ("minimize", "maximize", "restore", "snap_left", "snap_right"):
            return set_window_state(action=action, title=target)

        elif action in ("click_element", "click_ui", "click_button"):
            return click_ui_element(
                element_name=params.get("element_name") or target,
                control_type=params.get("control_type", ""),
                window=params.get("window", ""),
            )

        elif action in ("handle_dialog", "dialog"):
            return handle_dialog(action=params.get("dialog_action", "accept"), value=value, title=target)

        elif action in ("observe_window", "inspect_window"):
            return observe_window_controls(window=target)

        else:
            return f"Unknown windows_control action: '{action}'."

    except Exception as e:
        return f"windows_control failed ({action}): {e}"


# ── Tool declarations auto-discovered by core/action_loader.py ───────────────
TOOLS = [
    {
        "name": "windows_control",
        "description": (
            "Controls Windows OS applications and native UI. "
            "Actions: open_application | close_application | switch_window | get_active_window | "
            "list_windows | minimize | maximize | restore | snap_left | snap_right | "
            "click_element | handle_dialog | observe_window."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "open_application | close_application | switch_window | get_active_window | list_windows | minimize | maximize | restore | snap_left | snap_right | click_element | handle_dialog | observe_window"
                },
                "target": {
                    "type": "STRING",
                    "description": "Application name, window title, or element name"
                },
                "value": {
                    "type": "STRING",
                    "description": "Optional value, path, or input text"
                },
                "control_type": {
                    "type": "STRING",
                    "description": "Optional UI control type: button | edit | tab | menu | list"
                },
                "dialog_action": {
                    "type": "STRING",
                    "description": "accept | dismiss | choose_file"
                },
                "force": {
                    "type": "BOOLEAN",
                    "description": "Force kill process on close"
                }
            },
            "required": ["action"]
        },
        "handler": windows_control,
    },
    {
        "name": "open_application",
        "description": "Opens a file by path, or an installed application (same as open_app, which should be preferred for apps).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "app_name": {"type": "STRING", "description": "Application name (e.g. 'notepad', 'calc', 'excel')"},
                "path": {"type": "STRING", "description": "Optional file path to open"}
            },
            "required": ["app_name"]
        },
        "handler": lambda parameters=None, **kwargs: open_application(
            (parameters or {}).get("app_name", ""),
            (parameters or {}).get("path", "")
        ),
    },
    {
        "name": "switch_window",
        "description": "Switches focus and activates an open application window.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING", "description": "Title or application name of window to focus"}
            },
            "required": ["title"]
        },
        "handler": lambda parameters=None, **kwargs: switch_window(
            (parameters or {}).get("title", "")
        ),
    },
    {
        "name": "get_active_window",
        "description": "Returns current foreground window title, process name, and bounds.",
        "parameters": {"type": "OBJECT", "properties": {}},
        "handler": lambda parameters=None, **kwargs: get_active_window_info(),
    },
]

