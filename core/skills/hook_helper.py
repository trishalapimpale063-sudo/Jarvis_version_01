"""
core/skills/hook_helper.py — Teach Mode's mouse and keyboard watcher, in its own small process.

Why a separate process: a Windows low-level hook is called for EVERY mouse movement and the whole PC's pointer waits for
it to return. Inside JARVIS that callback has to queue behind speech, screen reading and the UI for Python's interpreter
lock, so the real pointer stuttered while Teach Mode was on. This process does nothing else, so its callbacks return at once.

It is started by core/skills/recorder.py only while Teach Mode is on, and it ends when Teach Mode ends, when JARVIS closes
its end of the pipe, or when JARVIS dies. It writes one JSON line per click, wheel turn and key press to its stdout (a
pipe to JARVIS, never a file) and keeps nothing. Mouse movement is not reported at all.

    ["ready", true, ""]
    ["m", "down"|"up", "left"|"right"|"middle", x, y, time]
    ["w", wheel_delta, x, y, time]
    ["k", vk, scan, ["shift", "ctrl", ...], caps_lock_on, keyboard_layout, time]

Standard library only, so it starts fast and cannot be broken by anything else in the project.
"""
from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
import time
from ctypes import wintypes


def main() -> int:
    out: "queue.SimpleQueue" = queue.SimpleQueue()
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)        # positions in real pixels, the same as JARVIS uses
    except Exception:
        pass
    LRESULT = ctypes.c_ssize_t
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    class MSLL(ctypes.Structure):
        _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

    class KBLL(ctypes.Structure):
        _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetKeyState.restype = ctypes.c_short
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    user32.GetKeyboardLayout.restype = ctypes.c_void_p
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    buttons = {0x201: ("down", "left"), 0x202: ("up", "left"), 0x204: ("down", "right"), 0x205: ("up", "right"),
               0x207: ("down", "middle"), 0x208: ("up", "middle")}

    def mouse_cb(n, wp, lp):
        if n == 0 and wp != 0x200:                              # 0x200 = movement: nothing to do, return at once
            try:
                m = ctypes.cast(lp, ctypes.POINTER(MSLL)).contents
                if wp in buttons:
                    out.put(["m", buttons[wp][0], buttons[wp][1], m.pt.x, m.pt.y, time.time()])
                elif wp == 0x20A:
                    out.put(["w", ctypes.c_short((m.mouseData >> 16) & 0xFFFF).value, m.pt.x, m.pt.y, time.time()])
            except Exception:
                pass
        return user32.CallNextHookEx(None, n, wp, lp)

    def key_cb(n, wp, lp):
        if n == 0 and wp in (0x100, 0x104):
            try:
                k = ctypes.cast(lp, ctypes.POINTER(KBLL)).contents
                down = lambda vk: bool(user32.GetAsyncKeyState(vk) & 0x8000)
                mods = [name for name, vk in (("shift", 0x10), ("ctrl", 0x11), ("alt", 0x12)) if down(vk)]
                if down(0x5B) or down(0x5C):
                    mods.append("win")
                hkl = user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None))
                out.put(["k", int(k.vk), int(k.scan), mods, bool(user32.GetKeyState(0x14) & 1), int(hkl or 0), time.time()])
            except Exception:
                pass
        return user32.CallNextHookEx(None, n, wp, lp)

    mouse_proc, key_proc = HOOKPROC(mouse_cb), HOOKPROC(key_cb)
    tid = kernel32.GetCurrentThreadId()
    hmod = kernel32.GetModuleHandleW(None)
    hm = user32.SetWindowsHookExW(14, mouse_proc, hmod, 0)
    hk = user32.SetWindowsHookExW(13, key_proc, hmod, 0)

    def write(obj) -> bool:
        try:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()
            return True
        except Exception:
            return False                                         # JARVIS is gone

    if not (hm and hk):
        write(["ready", False, f"Windows refused the input hooks (error {ctypes.GetLastError()})."])
        for h in (hm, hk):
            if h:
                user32.UnhookWindowsHookEx(h)
        return 1
    write(["ready", True, ""])

    def quit_loop():
        user32.PostThreadMessageW(tid, 0x0012, 0, 0)            # WM_QUIT

    def writer():
        while True:
            item = out.get()
            if item is None or not write(item):
                quit_loop()
                return

    def stdin_watch():                                           # any byte, or the pipe closing, ends the watch
        try:
            sys.stdin.buffer.read(1)
        except Exception:
            pass
        quit_loop()

    threading.Thread(target=writer, daemon=True).start()
    threading.Thread(target=stdin_watch, daemon=True).start()
    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
    finally:
        user32.UnhookWindowsHookEx(hm)
        user32.UnhookWindowsHookEx(hk)
        out.put(None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
