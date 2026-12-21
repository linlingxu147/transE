"""Win32 底层封装：DPI 感知、屏幕抓取、窗口枚举、抓屏排除。

只用 ctypes，不依赖第三方库。抓帧走 CreateDIBSection + BitBlt，
直接拿到一块可被 numpy 零拷贝映射的 BGRA 内存，单帧 1080p 约 5–12ms。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass

import numpy as np

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

SRCCOPY = 0x00CC0020
BI_RGB = 0
DIB_RGB_COLORS = 0
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WDA_MONITOR = 0x00000001
WDA_NONE = 0x00000000
DWMWA_EXTENDED_FRAME_BOUNDS = 9
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
# 让窗口自渲染（含 DirectComposition/Chromium 内容），结果不含任何遮挡物
PW_RENDERFULLCONTENT = 0x00000002

user32.GetDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
]
MONITOR_DEFAULTTONEAREST = 2
user32.MonitorFromPoint.restype = ctypes.c_void_p
user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.PrintWindow.restype = wintypes.BOOL
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                            ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.WindowFromPoint.restype = wintypes.HWND
user32.WindowFromPoint.argtypes = [wintypes.POINT]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def monitor_rect_at(x: int, y: int) -> tuple[int, int, int, int] | None:
    """物理坐标所在显示器的完整矩形（物理像素）。

    Qt 的 screen.geometry() 是逻辑坐标，多屏混合缩放时「逻辑×dpr」并不等于
    物理原点（各屏逻辑桌面是拼接出来的）。要判断一块物理矩形有没有跨出
    显示器，只能问 Win32：进程已设 per-monitor DPI aware，返回值就是物理像素。
    """
    try:
        hmon = user32.MonitorFromPoint(
            wintypes.POINT(int(x), int(y)), MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return None
        r = info.rcMonitor
        return (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))
    except Exception:
        return None


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    rect: tuple[int, int, int, int]  # 物理像素 x, y, w, h

    @property
    def label(self) -> str:
        return f"{self.title[:48]}  [{self.rect[2]}×{self.rect[3]}]"


def set_dpi_awareness() -> None:
    """必须在创建 QApplication 之前调用，否则坐标全乱。"""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def exclude_from_capture(hwnd: int) -> bool:
    """让覆盖窗对抓屏 API 不可见（Win10 2004+）。失败则退化为黑屏排除。"""
    try:
        if user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE):
            return True
        return bool(user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_MONITOR))
    except Exception:
        return False


def allow_capture(hwnd: int) -> bool:
    """解除抓屏排除，让系统截图 / 录屏能拍到这一层。

    只在捕获循环停住时用（暂停态）。运行中解除会让 OCR 抓到自己渲染的
    译文，与原文不一致 → 判脏 → 再翻一遍，形成死循环。
    """
    try:
        return bool(user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_NONE))
    except Exception:
        return False


def get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """优先用 DWM 的扩展边框，避免 Windows 10 的不可见边框带来 8px 偏移。"""
    rect = wintypes.RECT()
    hr = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd), wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
        ctypes.byref(rect), ctypes.sizeof(rect),
    )
    if hr != 0:
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return None
    return (rect.left, rect.top, w, h)


def list_windows(min_w: int = 320, min_h: int = 200,
                 exclude_pid: int | None = None) -> list[WindowInfo]:
    """枚举可翻译的顶层窗口。

    exclude_pid 用来排掉调用方自己的窗口：不按标题猜，按进程归属判定。
    """
    result: list[WindowInfo] = []

    def _pid_of(hwnd) -> int:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            if exclude_pid is not None and _pid_of(hwnd) == exclude_pid:
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            if not title:
                return True
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if ex & WS_EX_TOOLWINDOW:
                return True
            rect = get_window_rect(hwnd)
            if not rect or rect[2] < min_w or rect[3] < min_h:
                return True
            result.append(WindowInfo(int(hwnd), title, rect))
        except Exception:
            pass
        return True

    user32.EnumWindows(_cb, 0)
    result.sort(key=lambda w: w.title.lower())
    return result


class ScreenCapturer:
    """固定尺寸的 DIB 抓取器，可复用同一块内存，避免每帧分配。

    给定 hwnd 时优先 PrintWindow(PW_RENDERFULLCONTENT)：窗口自渲染自身内容，
    不含控制面板/通知等任何遮挡物（真窗口捕获）。失败或空帧退回整屏 BitBlt。
    """

    def __init__(self, width: int, height: int, hwnd: int | None = None):
        if width <= 0 or height <= 0:
            raise ValueError("capture size must be positive")
        self.width, self.height = width, height
        self._hwnd = hwnd
        # 先把句柄与关闭标记摆好：中途失败时 close()（含 __del__）才知道有
        # 什么要还，否则已拿到的 DC 会一路泄漏到进程结束。
        self._closed = False
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_obj = None
        self._buf = None
        self._arr = None
        try:
            self._hdc_screen = user32.GetDC(None)
            self._hdc_mem = gdi32.CreateCompatibleDC(self._hdc_screen)
            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height  # 负数 = 自上而下
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB
            self._ppv = ctypes.c_void_p()
            self._hbmp = gdi32.CreateDIBSection(
                self._hdc_screen, ctypes.byref(bmi), DIB_RGB_COLORS,
                ctypes.byref(self._ppv), None, 0,
            )
            if not self._hbmp:
                raise OSError("CreateDIBSection failed")
            self._old_obj = gdi32.SelectObject(self._hdc_mem, self._hbmp)
            self._buf = (ctypes.c_ubyte * (width * height * 4)).from_address(self._ppv.value)
            self._arr = np.ctypeslib.as_array(self._buf).reshape(height, width, 4)
        except BaseException:
            self.close()
            raise

    def _is_blank(self) -> bool:
        sample = self._arr[::8, ::8, :3]
        return int(sample.max()) - int(sample.min()) == 0

    def grab(self, x: int, y: int) -> np.ndarray:
        """返回 HxWx4 BGRA 的副本（副本，避免被下一帧覆盖）。"""
        if self._hwnd:
            if user32.PrintWindow(wintypes.HWND(self._hwnd), self._hdc_mem,
                                  PW_RENDERFULLCONTENT) and not self._is_blank():
                return self._arr.copy()
        ok = gdi32.BitBlt(
            self._hdc_mem, 0, 0, self.width, self.height,
            self._hdc_screen, x, y, SRCCOPY,
        )
        if not ok:
            raise OSError(f"BitBlt failed: {ctypes.get_last_error()}")
        return self._arr.copy()

    def close(self) -> None:
        if getattr(self, "_closed", True):
            return
        self._closed = True
        try:
            # 先把旧对象选回 DC，再删位图；直接删仍被选中的 GDI 对象会泄漏。
            if self._hdc_mem and self._old_obj:
                gdi32.SelectObject(self._hdc_mem, self._old_obj)
            if self._hbmp:
                gdi32.DeleteObject(self._hbmp)
            if self._hdc_mem:
                gdi32.DeleteDC(self._hdc_mem)
            if self._hdc_screen:
                user32.ReleaseDC(None, self._hdc_screen)
        except Exception:
            pass
        finally:
            self._hdc_screen = self._hdc_mem = None
            self._hbmp = self._old_obj = None

    def __del__(self):
        self.close()
