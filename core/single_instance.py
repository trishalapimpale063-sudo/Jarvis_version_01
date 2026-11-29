"""
core/single_instance.py — only one JARVIS at a time.

Two copies were found running together on 13 Nov 2026 (started 7 seconds apart by a double launch; the log shows the
same on 11 Nov). Each opens the microphone and its own voice session, so each hears the other's reply through the
speakers as somebody talking, both answer, and both write the same settings and chat files.

acquire() takes a named Windows mutex that lives exactly as long as this process. A second JARVIS finds it taken,
brings the first one's window to the front and exits.
"""
from __future__ import annotations

import ctypes
import os
import platform

_NAME = "Local\\JARVIS_Upgraded_Assistant_SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_handle = None                    # kept for the life of the process: closing it would release the mutex


def acquire(name: str = _NAME) -> bool:
    """True when this is the only JARVIS. Anywhere but Windows, or if the check itself fails, the answer is True:
    a broken guard must never stop the assistant from starting."""
    global _handle
    if platform.system() != "Windows":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        h = kernel32.CreateMutexW(None, False, name)
        if not h:
            return True
        if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(ctypes.c_void_p(h))
            return False
        _handle = h
        return True
    except Exception as e:
        print(f"[SingleInstance] check skipped: {type(e).__name__}: {e}")
        return True


def release() -> None:
    """Only for tests: a real process simply exits."""
    global _handle
    if _handle:
        try:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(_handle))
        except Exception:
            pass
        _handle = None


def show_existing() -> bool:
    """Bring the JARVIS that is already running to the front. Best effort; False when its window was not found."""
    if platform.system() != "Windows":
        return False
    try:
        import psutil
        me = os.getpid()
        pids = set()
        for p in psutil.process_iter(["pid", "cmdline"]):
            cmd = [str(c).lower() for c in (p.info["cmdline"] or [])]
            if p.info["pid"] != me and cmd and "python" in cmd[0] and any(c.endswith("main.py") for c in cmd):
                pids.add(p.info["pid"])
        if not pids:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def each(hwnd, _lparam):
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
            if pid.value in pids and user32.IsWindowVisible(ctypes.c_void_p(hwnd)) and user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd)) > 0:
                found.append(hwnd)
            return True
        user32.EnumWindows(each, None)
        if not found:
            return False
        hwnd = ctypes.c_void_p(found[0])
        user32.ShowWindow(hwnd, 9)            # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as e:
        print(f"[SingleInstance] could not show the running JARVIS: {type(e).__name__}: {e}")
        return False
