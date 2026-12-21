"""键盘输出：把译文送进目标窗口的输入框（例如游戏聊天框）。

两条通道，按目标程序吃哪一种来选：

- type：SendInput + KEYEVENTF_UNICODE，逐字符注入。走的是系统输入队列，
  和手打等价，绝大多数聊天框、输入框都能收到；中文/emoji 也能过。
- paste：先写系统剪贴板，再发 Ctrl+V。一秒钟能灌进几百字，但一部分游戏
  主动屏蔽粘贴，这时只能退回 type。

两种都要先把目标窗口拉到前台：焦点不在它身上时，键会打进我们自己的界面。
用纯 ctypes 实现，不引 pywin32 / pyautogui——后者是全局钩子，反作弊更容易盯上。
"""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_CONTROL = 0x11
VK_RETURN = 0x0D
VK_V = 0x56
SW_RESTORE = 9
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
GMEM_ZEROINIT = 0x0040

ULONG_PTR = ctypes.c_size_t


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HANDLE
kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
kernel32.GlobalFree.argtypes = [wintypes.HANDLE]
kernel32.GlobalFree.restype = wintypes.HANDLE


def _send(*inputs: INPUT) -> bool:
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    return sent == len(inputs)


def _key_event(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    ev = INPUT(type=INPUT_KEYBOARD)
    ev.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return ev


def _send_vk(vk: int) -> bool:
    return _send(_key_event(vk, 0, 0), _key_event(vk, 0, KEYEVENTF_KEYUP))


def foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def foreground_pid() -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    return int(pid.value)


def window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
    return int(pid.value)


def focus(hwnd: int) -> bool:
    """把目标窗口拉到前台。Windows 只允许前台进程夺焦，所以用
    AttachThreadInput 临时附着到当前前台线程，再设置。"""
    if not hwnd:
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        if foreground_hwnd() == hwnd:
            return True
        fg = user32.GetForegroundWindow()
        cur = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(fg_tid) and bool(user32.AttachThreadInput(cur, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(cur, fg_tid, False)
        time.sleep(0.06)
        return ok or foreground_hwnd() == hwnd
    except Exception:
        return False


def type_text(text: str, delay: float = 0.004, enter: bool = False) -> bool:
    """逐字符键入。用 UTF-16 码元发送，中文与 emoji 都能过。

    delay 是字符间隔：0 最快，但有的游戏会吞掉同帧到达的按键；
    默认 4ms（约 250 字符/秒），稳定且看不出停顿。
    """
    if not text and not enter:
        return True
    ok = True
    for ch in text:
        if ch == "\n":
            ok = _send_vk(VK_RETURN) and ok
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            scan = int.from_bytes(units[i:i + 2], "little")
            ok = _send(_key_event(0, scan, KEYEVENTF_UNICODE),
                       _key_event(0, scan, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)) and ok
            if delay:
                time.sleep(delay)
    if enter:
        ok = _send_vk(VK_RETURN) and ok
    return ok


def _read_clipboard_text() -> str | None:
    """读当前剪贴板文本；不是纯文本（文件/图片等）或打不开返回 None。

    用 CF_UNICODETEXT 只能无损还原文本，非文本内容无法复制回来，调用方
    据此决定是否恢复。
    """
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()


def _set_clipboard(text: str) -> bool:
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(data))
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            kernel32.GlobalFree(handle)      # 锁不上也得把这块还回去
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if user32.SetClipboardData(CF_UNICODETEXT, handle):
            return True                     # 所有权已交给剪贴板，不能再 free
        kernel32.GlobalFree(handle)          # 剪贴板没收下，所有权还在我们手里
        return False
    finally:
        user32.CloseClipboard()


def paste_text(text: str, enter: bool = False, settle: float = 0.08) -> bool:
    # 写剪贴板前先记下用户原来复制的文本：粘贴通道用完要放回去，
    # 不能每说一句译文就把用户剪贴板永久覆盖掉。
    previous = _read_clipboard_text()
    if not _set_clipboard(text):
        if previous:
            _set_clipboard(previous)     # 失败也尽量还原原剪贴板
        return False
    ok = False
    try:
        time.sleep(settle)          # 剪贴板是异步消费的，紧接着发键会粘出空
        ok = _send(_key_event(VK_CONTROL, 0, 0),
                   _key_event(VK_V, 0, 0),
                   _key_event(VK_V, 0, KEYEVENTF_KEYUP),
                   _key_event(VK_CONTROL, 0, KEYEVENTF_KEYUP))
        if enter:
            time.sleep(0.03)
            ok = _send_vk(VK_RETURN) and ok
    finally:
        # 等目标窗口把 Ctrl+V 消费完再还原。原内容不是文本时（None）
        # 无法无损还原，保持现状，不伪造一份空文本盖掉文件/图片。
        if previous is not None:
            time.sleep(0.05)
            _set_clipboard(previous)
    return ok


def deliver(text: str, mode: str = "type", enter: bool = False,
            hwnd: int | None = None, delay: float = 0.004,
            allow_self: bool = False,
            expect_pid: int | None = None) -> tuple[bool, str]:
    """把 text 打到目标窗口。返回 (是否成功, 说明)。

    hwnd 为空表示打在当前前台窗口——但前台是本程序时直接放弃：
    往自己的设置面板里打字没有任何意义，还容易误触按钮。

    expect_pid 是选窗口时记下的进程号。HWND 会被系统回收给别的进程，
    句柄还在、窗口却换了主人——打错窗口比不输出严重得多，所以交付前
    重新核对一遍。
    """
    text = (text or "").strip()
    if not text:
        return False, "没有可输出的译文"
    if hwnd:
        target = int(hwnd)
        if not user32.IsWindow(wintypes.HWND(target)):
            return False, "目标窗口已关闭，请重新选择"
        if expect_pid and window_pid(target) != int(expect_pid):
            return False, "目标窗口句柄已被系统回收，请重新选择"
        if not focus(target):
            return False, "目标窗口没能切到前台"
    if not allow_self and foreground_pid() == os.getpid():
        return False, "焦点在本程序，已跳过输入"
    ok = paste_text(text, enter=enter) if mode == "paste" else type_text(text, delay, enter)
    return (ok, "" if ok else "SendInput 被系统拒绝")
