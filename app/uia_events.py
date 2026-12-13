"""事件驱动桌面通道（第二轮重设计 ②）：让应用把变化推给我们。

用 UIA 原生事件订阅替代轮询/抓帧差分：
  * FocusChanged / WindowOpened（全局）——感知窗口切换，重订阅当前窗口子树；
  * TextChanged / StructureChanged（当前窗口子树）——正文/控件变化即时通知。

实测（lab/v2 E1）：订阅空闲 CPU 0%，TextChanged 中位 ~6ms。
comtypes 回调在 MTA 线程触发，经 Qt 信号（队列连接）安全投递到主线程。
本模块只发"有变化"信号，去抖与刷新由消费方（膜/监督者）决定。
"""
from __future__ import annotations

import ctypes
import threading

from PySide6.QtCore import QObject, Signal

from .uia_text import foreground_hwnd

# UIA 事件 ID
EV_STRUCTURE = 20002
EV_MENU = 20003
EV_FOCUS = 20005
EV_TEXT = 20015
EV_WINDOW = 20016
TREE_SUBTREE = 7
TREE_DESCENDANTS = 4


class UiaEventWatcher(QObject):
    focus_changed = Signal(int)        # hwnd
    text_changed = Signal(int)         # hwnd
    window_opened = Signal(int)        # hwnd
    structure_changed = Signal(int)

    def __init__(self):
        super().__init__()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stops: list[threading.Event] = []
        self._uia = None
        self._handlers: list = []
        self._subscribed_hwnd = 0
        self._lock = threading.Lock()
        self._error = ""

    def start(self):
        if self.running():
            return
        # 每次启动一个新令牌：旧线程哪怕还在退订，也只会看到自己那个已置位的令牌
        token = threading.Event()
        self._stops = [s for s in self._stops if not s.is_set()]
        self._stops.append(token)
        self._stop = token
        self._thread = threading.Thread(target=self._run, args=(token,),
                                        daemon=True, name="uia-events")
        self._thread.start()

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive()
                    and not self._stop.is_set())

    def stop(self):
        """只发信号：COM 对象属于 MTA 线程，跨线程调它会崩（0xC0000005）。"""
        for tok in self._stops:
            tok.set()
        self._stop.set()

    # ---- MTA 线程 ----
    def _run(self, token: threading.Event):
        global comtypes
        uia = None
        try:
            import sys
            from pathlib import Path
            vendor = str(Path(__file__).resolve().parent / "vendor")
            if vendor not in sys.path:
                sys.path.insert(0, vendor)
            sys.coinit_flags = 0
            ctypes.windll.ole32.CoInitializeEx(None, 0)   # MTA
            import comtypes
            import comtypes.client
            from comtypes.gen import UIAutomationClient as UIA
            uia = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
            self._uia = uia
            self._register(uia, UIA)
            # 保持线程存活以接收回调
            while not token.wait(0.2):
                pass
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            # 退订与释放都留在本线程，别让主线程碰
            if uia is not None:
                try:
                    uia.RemoveAllEventHandlers()
                except Exception:
                    pass
                if self._uia is uia:
                    self._uia = None
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass

    def _register(self, uia, UIA):
        watcher = self

        class FocusHandler(comtypes.COMObject):
            _com_interfaces_ = [UIA.IUIAutomationFocusChangedEventHandler]

            def HandleFocusChangedEvent(self, sender):
                hwnd = foreground_hwnd()
                watcher._resubscribe(hwnd, uia)
                watcher.focus_changed.emit(hwnd)
                return 0

        class WindowHandler(comtypes.COMObject):
            _com_interfaces_ = [UIA.IUIAutomationEventHandler]

            def HandleAutomationEvent(self, sender, eventId):
                watcher.window_opened.emit(foreground_hwnd())
                return 0

        class TextHandler(comtypes.COMObject):
            _com_interfaces_ = [UIA.IUIAutomationEventHandler]

            def HandleAutomationEvent(self, sender, eventId):
                watcher.text_changed.emit(watcher._subscribed_hwnd)
                return 0

        class StructHandler(comtypes.COMObject):
            _com_interfaces_ = [UIA.IUIAutomationStructureChangedEventHandler]

            def HandleStructureChangedEvent(self, sender, changeType, runtimeId):
                watcher.structure_changed.emit(watcher._subscribed_hwnd)
                return 0

        self._focus_h = FocusHandler()
        self._window_h = WindowHandler()
        self._text_h = TextHandler()
        self._struct_h = StructHandler()
        self._handlers = [self._focus_h, self._window_h, self._text_h, self._struct_h]
        uia.AddFocusChangedEventHandler(None, self._focus_h)
        uia.AddAutomationEventHandler(EV_WINDOW, uia.GetRootElement(),
                                      TREE_SUBTREE, None, self._window_h)
        self._resubscribe(foreground_hwnd(), uia)

    def _resubscribe(self, hwnd: int, uia=None):
        uia = uia if uia is not None else self._uia
        if not hwnd or hwnd == self._subscribed_hwnd or uia is None:
            return
        with self._lock:
            try:
                # 撤掉旧窗口子树订阅
                if self._subscribed_hwnd:
                    try:
                        uia.RemoveAutomationEventHandler(EV_TEXT, self._prev_el, self._text_h)
                    except Exception:
                        pass
                    try:
                        uia.RemoveStructureChangedEventHandler(self._prev_el, None, self._struct_h)
                    except Exception:
                        pass
                el = uia.ElementFromHandle(hwnd)
                if el is None:
                    return
                uia.AddAutomationEventHandler(EV_TEXT, el, TREE_SUBTREE, None, self._text_h)
                uia.AddStructureChangedEventHandler(el, TREE_SUBTREE, None, self._struct_h)
                self._prev_el = el
                self._subscribed_hwnd = hwnd
            except Exception:
                pass