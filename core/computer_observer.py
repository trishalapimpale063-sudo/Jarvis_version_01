"""
core/computer_observer.py — State Observation and Inspection for General Computer Use.

Provides real-time inspection of:
- Active window, top-level applications, and process details.
- Windows UI Automation and accessibility tree controls (buttons, inputs, menus, tabs).
- Error dialogs, confirmation popups, and file pickers.
- Filesystem path and metadata verification.
- Browser session URL, title, and readiness.
- Application readiness checks (WaitForInputIdle).
"""
from __future__ import annotations

import ctypes
import platform
import time
from dataclasses import dataclass
from typing import Any, Optional

_OS = platform.system()

# Windows Win32 API structures and constants
if _OS == "Windows":
    import win32con
    import win32gui
    import win32process
    import psutil
    try:
        from pywinauto import Application, Desktop
        _PYWINAUTO = True
    except ImportError:
        _PYWINAUTO = False
else:
    _PYWINAUTO = False


_cached_desk = None

def ensure_default_desktop() -> bool:
    """Ensures the current thread is attached to the interactive 'default' desktop on Windows.
    This enables background workers and subshells to reliably inspect and interact with the user's desktop."""
    global _cached_desk
    if _OS != "Windows":
        return True
    try:
        if _cached_desk is None:
            GENERIC_ALL = 0x10000000
            _cached_desk = ctypes.windll.user32.OpenDesktopW("default", 0, False, GENERIC_ALL)
        if _cached_desk:
            ctypes.windll.user32.SetThreadDesktop(_cached_desk)
            return True
    except Exception:
        pass
    return False


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    pid: int
    class_name: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom
    is_visible: bool
    is_minimized: bool
    is_maximized: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "process_name": self.process_name,
            "pid": self.pid,
            "class_name": self.class_name,
            "rect": {
                "left": self.rect[0], "top": self.rect[1],
                "right": self.rect[2], "bottom": self.rect[3],
                "width": max(0, self.rect[2] - self.rect[0]),
                "height": max(0, self.rect[3] - self.rect[1]),
            },
            "is_visible": self.is_visible,
            "is_minimized": self.is_minimized,
            "is_maximized": self.is_maximized,
        }


def get_active_window() -> Optional[WindowInfo]:
    """Returns info about the currently active / foreground window."""
    if _OS != "Windows":
        return None
    ensure_default_desktop()
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return None
        return _get_window_info(hwnd)
    except Exception as e:
        print(f"[ComputerObserver] get_active_window error: {e}")
        return None


def _get_window_info(hwnd: int) -> Optional[WindowInfo]:
    try:
        title = win32gui.GetWindowText(hwnd).strip()
        class_name = win32gui.GetClassName(hwnd)
        rect = win32gui.GetWindowRect(hwnd)
        is_visible = bool(win32gui.IsWindowVisible(hwnd))

        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            process_name = psutil.Process(pid).name()
        except Exception:
            process_name = "unknown"

        placement = win32gui.GetWindowPlacement(hwnd)
        # placement[1]: 1=normal, 2=minimized, 3=maximized
        show_cmd = placement[1] if placement else 1
        is_minimized = (show_cmd == win32con.SW_SHOWMINIMIZED)
        is_maximized = (show_cmd == win32con.SW_SHOWMAXIMIZED)

        return WindowInfo(
            hwnd=hwnd,
            title=title,
            process_name=process_name,
            pid=pid,
            class_name=class_name,
            rect=rect,
            is_visible=is_visible,
            is_minimized=is_minimized,
            is_maximized=is_maximized,
        )
    except Exception:
        return None


def list_windows(visible_only: bool = True, skip_system: bool = True) -> list[WindowInfo]:
    """Lists all open top-level windows on the desktop."""
    if _OS != "Windows":
        return []
    ensure_default_desktop()

    result: list[WindowInfo] = []
    # Ignored shell / helper windows
    system_classes = {
        "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
        "Windows.UI.Core.CoreWindow", "ApplicationFrameWindow",
        "DesktopWindowXamlSource", "GDI+ Window (Explorer.EXE)",
        "EdgeUiInputWndClass",
    }
    system_titles = {"Task Switching", "Battery Meter", "Network Flyout", "Volume Control"}

    def _enum_callback(hwnd, _lparam):
        try:
            if visible_only and not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if not title and visible_only:
                return True
            class_name = win32gui.GetClassName(hwnd)
            if skip_system and (class_name in system_classes or title in system_titles):
                return True

            info = _get_window_info(hwnd)
            if info:
                # Filter out zero-size invisible offscreen artifacts
                w = info.rect[2] - info.rect[0]
                h = info.rect[3] - info.rect[1]
                if visible_only and (w <= 1 or h <= 1):
                    return True
                result.append(info)
        except Exception:
            pass
        return True

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
    cb_proc = EnumWindowsProc(_enum_callback)
    if _cached_desk:
        ctypes.windll.user32.EnumDesktopWindows(_cached_desk, cb_proc, 0)
    else:
        ctypes.windll.user32.EnumWindows(cb_proc, 0)
    return result


def find_window(query: str, visible_only: bool = True) -> Optional[WindowInfo]:
    """Finds the first window matching query in title or process name."""
    if not query:
        return None
    q = query.lower().strip()
    windows = list_windows(visible_only=visible_only, skip_system=False)

    # 1. Exact title match
    for w in windows:
        if w.title.lower() == q:
            return w

    # 2. Substring in title
    for w in windows:
        if q in w.title.lower():
            return w

    # 3. Substring in process name
    for w in windows:
        if q in w.process_name.lower():
            return w

    return None


def activate_window(target: int | str | WindowInfo) -> bool:
    """Brings the window to foreground reliably using Win32 API."""
    if _OS != "Windows":
        return False
    ensure_default_desktop()

    hwnd = 0
    if isinstance(target, WindowInfo):
        hwnd = target.hwnd
    elif isinstance(target, int):
        hwnd = target
    elif isinstance(target, str):
        w = find_window(target)
        if w:
            hwnd = w.hwnd

    if not hwnd or not win32gui.IsWindow(hwnd):
        return False

    try:
        # Restore if minimized
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)

        # AttachThreadInput bypass for Windows foreground restrictions
        current_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fore_hwnd = win32gui.GetForegroundWindow()
        fore_tid, _ = win32process.GetWindowThreadProcessId(fore_hwnd)

        attached = False
        if fore_tid and fore_tid != current_tid:
            ctypes.windll.user32.AttachThreadInput(current_tid, fore_tid, True)
            attached = True

        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)

        if attached:
            ctypes.windll.user32.AttachThreadInput(current_tid, fore_tid, False)

        time.sleep(0.2)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        print(f"[ComputerObserver] activate_window failed: {e}")
        return False


def inspect_window_controls(
    target: int | str | WindowInfo | None = None,
    max_elements: int = 50,
    *, public_labels_only: bool = False,
) -> list[dict[str, Any]]:
    """Extracts UI elements and controls (buttons, inputs, menus, tabs, lists) from a window using pywinauto."""
    ensure_default_desktop()
    hwnd = 0
    if target is None:
        active = get_active_window()
        if active:
            hwnd = active.hwnd
    elif isinstance(target, WindowInfo):
        hwnd = target.hwnd
    elif isinstance(target, int):
        hwnd = target
    elif isinstance(target, str):
        w = find_window(target)
        if w:
            hwnd = w.hwnd

    if not hwnd or not _PYWINAUTO:
        return []

    elements: list[dict[str, Any]] = []
    try:
        # Try Win32 backend first
        app = Application(backend="win32").connect(handle=hwnd)
        win = app.window(handle=hwnd)
        children = win.children()

        for idx, child in enumerate(children[:max_elements]):
            try:
                rect = child.rectangle()
                class_name = child.class_name()
                is_visible = child.is_visible()
                if public_labels_only and (not is_visible or class_name.lower() not in {"button", "static", "systabcontrol32"}):
                    continue
                text = child.window_text().strip()
                is_enabled = child.is_enabled()

                # Infer control type
                control_type = "control"
                cls_lower = class_name.lower()
                if "button" in cls_lower:
                    control_type = "button"
                elif "edit" in cls_lower:
                    control_type = "edit"
                elif "combo" in cls_lower:
                    control_type = "combobox"
                elif "list" in cls_lower:
                    control_type = "list"
                elif "tree" in cls_lower:
                    control_type = "tree"
                elif "tab" in cls_lower:
                    control_type = "tab"
                elif "static" in cls_lower:
                    control_type = "label"

                elements.append({
                    "index": idx,
                    "handle": child.handle,
                    "text": text,
                    "control_type": control_type,
                    "class_name": class_name,
                    "rect": {"left": rect.left, "top": rect.top, "right": rect.right, "bottom": rect.bottom},
                    "center": ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2),
                    "is_visible": is_visible,
                    "is_enabled": is_enabled,
                })
            except Exception:
                continue

    except Exception as e:
        print(f"[ComputerObserver] inspect_window_controls error: {e}")

    return elements


def find_control(
    target_window: int | str | None = None,
    name: str = "",
    control_type: str = "",
) -> Optional[dict[str, Any]]:
    """Finds a specific control inside a window by text substring or control type."""
    controls = inspect_window_controls(target_window)
    name_l = name.lower().strip() if name else ""
    type_l = control_type.lower().strip() if control_type else ""

    for c in controls:
        c_text = c.get("text", "").lower()
        c_type = c.get("control_type", "").lower()

        if name_l and type_l:
            if name_l in c_text and type_l in c_type:
                return c
        elif name_l:
            if name_l in c_text:
                return c
        elif type_l:
            if type_l in c_type:
                return c

    return None


def detect_dialog_or_error(hwnd: int | None = None) -> Optional[dict[str, Any]]:
    """Detects whether an error dialog, modal popup, confirmation box, or file dialog is active."""
    ensure_default_desktop()
    windows = list_windows(visible_only=True, skip_system=True)
    dialog_classes = {"#32770", "TaskDialog", "OperationStatusWindow", "DirectUIHWND"}

    for w in windows:
        if hwnd and w.hwnd != hwnd and w.pid != _get_window_pid(hwnd):
            continue

        is_dialog = False
        title_lower = w.title.lower()
        if w.class_name in dialog_classes:
            is_dialog = True
        elif any(k in title_lower for k in ("error", "warning", "confirm", "alert", "save as", "open", "replace")):
            is_dialog = True

        if is_dialog:
            controls = inspect_window_controls(w.hwnd, max_elements=20)
            buttons = [c["text"] for c in controls if c["control_type"] == "button" and c["text"]]
            labels = [c["text"] for c in controls if c["control_type"] == "label" and c["text"]]
            return {
                "hwnd": w.hwnd,
                "title": w.title,
                "class_name": w.class_name,
                "process_name": w.process_name,
                "buttons": buttons,
                "message": " ".join(labels) if labels else w.title,
            }
    return None


def _get_window_pid(hwnd: int) -> int:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return pid
    except Exception:
        return 0


def wait_for_window(query: str, timeout: float = 10.0) -> Optional[WindowInfo]:
    """Polls until a window matching query appears or timeout expires."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        w = find_window(query)
        if w and w.is_visible:
            return w
        time.sleep(0.3)
    return None


def wait_for_window_close(hwnd: int, timeout: float = 10.0) -> bool:
    """Polls until the specified window is closed or no longer visible."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return True
        time.sleep(0.3)
    return False


def get_browser_state() -> dict[str, Any]:
    """Inspects active browser session from browser_control if loaded."""
    try:
        from actions import browser_control
        reg = getattr(browser_control, "_registry", None)
        if reg:
            active_b = reg._active_browser
            has_session = reg.has(active_b) if active_b else reg.has()
            return {
                "active_browser": active_b,
                "has_session": has_session,
                "open_sessions": list(reg._sessions.keys()),
            }
    except Exception:
        pass
    return {"has_session": False}


def take_observation_snapshot() -> dict[str, Any]:
    """Takes a comprehensive snapshot of the computer state for execution context."""
    active_win = get_active_window()
    open_wins = list_windows(visible_only=True)
    browser_st = get_browser_state()

    # Identify open File Explorer windows
    explorer_windows = [
        {"hwnd": w.hwnd, "title": w.title}
        for w in open_wins if "explorer" in w.process_name.lower() or "cabinetwclass" in w.class_name.lower()
    ]

    return {
        "active_window": active_win.to_dict() if active_win else None,
        "open_applications": [{"title": w.title, "process": w.process_name} for w in open_wins[:12]],
        "explorer_windows": explorer_windows,
        "browser_state": browser_st,
        "timestamp": time.time(),
    }
