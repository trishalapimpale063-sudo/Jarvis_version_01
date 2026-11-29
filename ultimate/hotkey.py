"""Windows shortcut reservation, with release polling for the configured keys only."""
import ctypes
from ctypes import wintypes
import sys
from PyQt6.QtCore import QAbstractNativeEventFilter, QTimer

HOTKEY_ID = 0x4A52
WM_HOTKEY = 0x0312


class PressShortcut(QAbstractNativeEventFilter):
    def __init__(self, window, begin, finish, abort):
        super().__init__()
        self.window, self.begin, self.finish, self.abort = window, begin, finish, abort
        self.registered = False
        self.hwnd = 0
        self.keys = ()
        self.timer = QTimer(window, interval=30)
        self.timer.timeout.connect(self._check)
        self._user = None
        if sys.platform == "win32":
            self._user = ctypes.WinDLL("user32", use_last_error=True)
            self._user.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
            self._user.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
            self._user.GetAsyncKeyState.argtypes = (ctypes.c_int,)
            self._user.GetAsyncKeyState.restype = ctypes.c_short

    def register(self, shortcut):
        self.close()
        if self._user is None:
            return "The global shortcut is available on Windows."
        ctrl, second, fn = shortcut.split("+")
        vk = 0x6F + int(fn[1:])
        second_mask, second_key = (4, 0x10) if second == "Shift" else (1, 0x12)
        self.hwnd = int(self.window.winId())
        self.registered = bool(self._user.RegisterHotKey(self.hwnd, HOTKEY_ID, 0x4000 | 2 | second_mask, vk))
        self.keys = (vk, 0x11, second_key) if self.registered else ()
        return "" if self.registered else f"{shortcut} is unavailable. Try another shortcut."

    def nativeEventFilter(self, event_type, message):
        if self.registered and bytes(event_type) in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.hWnd == self.hwnd and msg.wParam == HOTKEY_ID:
                if not self.timer.isActive() and self._held() and self.begin():
                    self.timer.start()
                return True, 0
        return False, 0

    def _held(self):
        return all(self._user.GetAsyncKeyState(key) & 0x8000 for key in self.keys)

    def _check(self):
        if not self._held():
            self.timer.stop()
            self.finish()

    def close(self):
        self.timer.stop()
        if self.registered:
            self._user.UnregisterHotKey(self.hwnd, HOTKEY_ID)
            self.registered = False
        self.abort()
