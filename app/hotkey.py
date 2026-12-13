"""全局热键：程序不在前台时也能开始/停止收音。

用 RegisterHotKey 而不是键盘钩子：钩子是全局注入，反作弊和杀软都会盯；
热键只是向系统登记一个组合，按键本身仍照常送到前台程序。

接收挂在 Qt 的事件循环上（installNativeEventFilter），所以最小化成
功能条、或者正在游戏里，都能收到。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_SPACE = 0x20
VK_S = 0x53
VK_Q = 0x51

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL


class _Emitter(QObject):
    triggered = Signal(int)


class GlobalHotkey(QAbstractNativeEventFilter):
    """id → 动作。注册失败的组合会在 register() 里返回 False，交给界面提示。"""

    def __init__(self) -> None:
        super().__init__()
        self._emit = _Emitter()
        self.triggered = self._emit.triggered
        self._ids: list[int] = []

    def register(self, hotkey_id: int, mods: int, vk: int) -> bool:
        ok = bool(user32.RegisterHotKey(None, hotkey_id, mods | MOD_NOREPEAT, vk))
        if ok:
            self._ids.append(hotkey_id)
        return ok

    def unregister_all(self) -> None:
        for i in self._ids:
            try:
                user32.UnregisterHotKey(None, i)
            except Exception:
                pass
        self._ids.clear()

    def nativeEventFilter(self, event_type, message):  # noqa: N802, ANN001
        try:
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                self.triggered.emit(int(msg.wParam))
        except Exception:
            pass
        return False