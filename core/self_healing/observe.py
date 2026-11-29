"""
core/self_healing/observe.py — State Observer and Action Verifier.

The observer reads only what is needed, cheaply (measured ~1 ms on this PC): the foreground window's process and title,
the open windows' processes, and whether a dialog box is up. No screenshots. Titles stay in memory; logs get process names.

The verifier knows what success LOOKS like for the tools where that can be checked without guessing:
    open_app / open_application   a window of that app exists
    switch_window                 the foreground window's title contains what was asked for
    file_controller / move / rename / create_folder   the path is (or is no longer) on disk
Everything else keeps the tool's own verdict (most JARVIS tools already verify, e.g. send_message, play_media).
A check that cannot be made returns None — "unknown", never "succeeded".
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable, Optional

_ALIASES = {"google chrome": "chrome", "microsoft edge": "msedge", "edge": "msedge", "file explorer": "explorer",
            "vs code": "code", "visual studio code": "code", "word": "winword", "powerpoint": "powerpnt",
            "command prompt": "cmd", "task manager": "taskmgr", "calculator": "calculator"}


class StateObserver:
    """Thin, injectable view of the desktop (tests pass a fake with the same methods)."""

    def active(self) -> dict:
        from core import computer_observer as co
        w = co.get_active_window()
        return {"process": w.process_name.lower(), "title": w.title, "hwnd": w.hwnd} if w else {}

    def windows(self) -> list[dict]:
        from core import computer_observer as co
        return [{"process": w.process_name.lower(), "title": w.title, "hwnd": w.hwnd, "minimized": w.is_minimized}
                for w in co.list_windows(visible_only=True, skip_system=True)]

    def dialog(self) -> Optional[dict]:
        from core import computer_observer as co
        for w in co.list_windows(visible_only=True, skip_system=False):
            if w.class_name in ("#32770", "TaskDialog"):
                return {"process": w.process_name.lower(), "title": w.title, "hwnd": w.hwnd}
        return None

    def activate(self, hwnd: int) -> bool:
        """JARVIS's proven focus routine (retries, and proves the window really is in front)."""
        from core import app_driver
        return bool(app_driver.front(hwnd))

    def path_exists(self, p: str) -> bool:
        return Path(p).expanduser().exists()

    def sleep(self, s: float) -> None:
        time.sleep(s)

    # ── derived ────────────────────────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def app_key(name: str) -> str:
        n = re.sub(r"\.exe$", "", (name or "").lower().strip())
        return _ALIASES.get(n, n)

    def find_app_window(self, app: str) -> Optional[dict]:
        key = self.app_key(app)
        if not key:
            return None
        words = [w for w in re.findall(r"[a-z0-9]+", key) if len(w) > 1]
        for w in self.windows():
            proc = w["process"].replace(".exe", "")
            title = w["title"].lower()
            if key == proc or key in proc or (words and all(x in title for x in words)) or (words and all(x in proc for x in words)):
                return w
        return None

    def wait_for(self, check: Callable[[], object], timeout: float, cancel=None, interval: float = 0.25):
        """Poll a real state check (never a blind sleep). Returns the check's value or None."""
        end = time.monotonic() + max(0.0, timeout)
        while True:
            v = check()
            if v:
                return v
            if time.monotonic() >= end or (cancel is not None and cancel.is_set()):
                return None
            self.sleep(interval)

    def state_key(self) -> str:
        """A short fingerprint of the relevant desktop state, to notice 'nothing changed since the last attempt'."""
        a = self.active()
        d = self.dialog()
        return f"{a.get('process', '')}|{a.get('title', '')[:40]}|{(d or {}).get('title', '')[:30]}|{len(self.windows())}"


_OPEN = {"open_app", "open_application"}
_FILE_TOOLS = {"move_file", "rename_file", "create_folder", "copy_file"}


class ActionVerifier:
    def __init__(self, observer: StateObserver):
        self.o = observer

    def expectation(self, tool: str, args: dict) -> str:
        if tool in _OPEN:
            return f"a window of '{args.get('app_name') or args.get('target') or ''}' is open"
        if tool == "switch_window":
            return f"the window '{args.get('title', '')}' is in front"
        if tool in _FILE_TOOLS or (tool == "file_controller" and args.get("action") in ("move", "rename", "create_folder", "copy")):
            return "the file operation is visible on disk"
        return ""

    def verify(self, tool: str, args: dict) -> tuple[Optional[bool], str]:
        """-> (True/False/None, evidence). None = this outcome cannot be checked here."""
        try:
            if tool in _OPEN or (tool == "windows_control" and str(args.get("action", "")).lower() == "open_application"):
                app = str(args.get("app_name") or args.get("target") or "")
                if not app:
                    return None, "no app name to check"
                w = self.o.find_app_window(app)
                return (True, f"{w['process']} window found") if w else (False, f"no window of '{app}' is open")
            if tool == "switch_window":
                want = str(args.get("title") or "").lower()
                a = self.o.active()
                if not want or not a:
                    return None, "nothing to compare"
                ok = want in a.get("title", "").lower() or self.o.app_key(want) in a.get("process", "")
                return ok, ("the right window is in front" if ok else f"'{a.get('process')}' is in front instead")
            if tool in _FILE_TOOLS or tool == "file_controller":
                dest = args.get("destination") or args.get("new_path")
                src = args.get("path") or args.get("source")
                act = str(args.get("action") or tool).lower()
                if not (src and Path(str(src)).is_absolute()):
                    return None, "no absolute path to check"
                if "create" in act:
                    return (self.o.path_exists(src), "the folder exists" if self.o.path_exists(src) else "the folder is missing")
                if dest and Path(str(dest)).is_absolute():
                    ok = self.o.path_exists(dest)
                    return ok, ("the destination exists" if ok else "the destination is missing")
                return None, "no destination to check"
        except Exception as e:
            return None, f"could not check ({type(e).__name__})"
        return None, ""
