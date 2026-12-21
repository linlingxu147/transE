"""翻译膜（第二轮重设计 ①）：按住即译、松开即走的全屏理解层。

交互：按住右 Ctrl → 整屏译文淡入；松开 → 淡出。F8 切原生覆盖/行间注。
渲染复用现有 overlay.paint_items / OverlayItem（底衬+字色继承+溢出缩字号），
译文样式（字色/字号/字重/背景）从原像素提取，看起来"原生长在那里"。

抓屏走 win32.ScreenCapturer 抓整个虚拟桌面（每次新建 DC，无缓存句柄失效问题），
OCR 固定在同一个常驻工作线程里（WindowsOcr 的 COM 会话与调用线程绑定），
翻译复用 TranslateService（共享缓存/词表/引擎）。

不注入进程；覆盖窗 WDA_EXCLUDEFROMCAPTURE 自排除，鼠标穿透（学习模式除外）。
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QObject, Qt, QTimer, QRectF, QPointF, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import win32
from .overlay import OverlayItem, paint_items
from .uia_text import clean_text, looks_meaningful, target_lang
from .win_ocr import WindowsOcr

user32 = ctypes.WinDLL("user32", use_last_error=True)

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
XBUTTON1, XBUTTON2 = 1, 2
GW_KEY = 0x8000
VK_XBUTTON1, VK_XBUTTON2 = 0x05, 0x06
VK_RCONTROL, VK_F8 = 0xA3, 0x77
DEFAULT_TRIGGER = {"kind": "key", "vk": VK_RCONTROL}
GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80, 0x08000000
HWND_TOPMOST = -1
SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x2, 0x1, 0x10

# 64 位原型：不声明时句柄会被截成 32 位，样式设置会打到错误的窗口上
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SetWindowPos.restype = wintypes.BOOL
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
# 轮询按键状态：普通键盘触发键不再装全局键盘钩子（每键都进 Python 回调会拖慢输入）
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short


def key_down(vk: int) -> bool:
    """全局按键是否按下（GetAsyncKeyState 高位置位）。"""
    try:
        return bool(user32.GetAsyncKeyState(int(vk)) & GW_KEY)
    except Exception:
        return False


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


# 触发键：键盘任意 VK，或鼠标侧键（1=后退，2=前进）
KEY_NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x14: "CapsLock",
    0x1B: "Esc", 0x20: "空格", 0x21: "PgUp", 0x22: "PgDn", 0x23: "End", 0x24: "Home",
    0x25: "←", 0x26: "↑", 0x27: "→", 0x28: "↓", 0x2C: "PrtSc", 0x2D: "Insert",
    0x2E: "Delete", 0x5B: "左 Win", 0x5C: "右 Win", 0x5D: "菜单键",
    0x60: "小键盘 0", 0x61: "小键盘 1", 0x62: "小键盘 2", 0x63: "小键盘 3",
    0x64: "小键盘 4", 0x65: "小键盘 5", 0x66: "小键盘 6", 0x67: "小键盘 7",
    0x68: "小键盘 8", 0x69: "小键盘 9",
    0x6A: "小键盘 *", 0x6B: "小键盘 +", 0x6D: "小键盘 -", 0x6E: "小键盘 .",
    0x6F: "小键盘 /", 0x90: "NumLock", 0x91: "ScrollLock",
    0xA0: "左 Shift", 0xA1: "右 Shift", 0xA2: "左 Ctrl", 0xA3: "右 Ctrl",
    0xA4: "左 Alt", 0xA5: "右 Alt",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
    0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
}
for _i in range(24):
    KEY_NAMES[0x70 + _i] = f"F{_i + 1}"


def normalize_trigger(raw) -> dict:
    """把配置里的触发键规范成 {'kind':'key','vk':n} / {'kind':'mouse','button':1|2}。

    坏值一律退回默认右 Ctrl：钩子里拿到非法值会静默失效，不如显式兜底。
    """
    try:
        if isinstance(raw, dict):
            kind = str(raw.get("kind", "")).lower()
            if kind == "mouse":
                b = int(raw.get("button", 0))
                if b in (XBUTTON1, XBUTTON2):
                    return {"kind": "mouse", "button": b}
            elif kind == "key":
                vk = int(raw.get("vk", 0))
                if 0 < vk < 256 and vk != VK_F8:      # F8 留给"切换呈现"
                    return {"kind": "key", "vk": vk}
    except Exception:
        pass
    return dict(DEFAULT_TRIGGER)


def vk_label(vk: int) -> str:
    if vk in KEY_NAMES:
        return KEY_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    return f"VK 0x{vk:02X}"


def trigger_label(tr) -> str:
    tr = normalize_trigger(tr)
    if tr["kind"] == "mouse":
        return "鼠标侧键 " + ("1 · 后退" if tr["button"] == XBUTTON1 else "2 · 前进")
    return vk_label(tr["vk"])


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL


def foreground_rect() -> tuple[int, int, int, int] | None:
    """前台窗口的物理像素范围。膜按"先译你在看的窗口"排序，首屏不用等整屏。"""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    r = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None
    return int(r.left), int(r.top), int(w), int(h)


def _inside(rect, box) -> bool:
    x, y, w, h = rect
    bx, by, bw, bh = box
    cx, cy = x + w / 2, y + h / 2
    return bx <= cx <= bx + bw and by <= cy <= by + bh


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_int,
                              wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_long


@dataclass
class PeekRegion:
    item: OverlayItem
    words: list = field(default_factory=list)   # [(word, logical rect)]
    src: str = ""


DRAG_THRESHOLD = 28          # 按下后移动超过这个距离才算"滑"，否则仍按点击处理
MAX_PHRASE_WORDS = 6         # 一次滑译最多取 6 个相邻词（再多就不像"短语"了）


def clamp_range(anchor: int, target: int, n: int,
                limit: int = MAX_PHRASE_WORDS) -> tuple[int, int]:
    """把锚点词与目标词收成同一行内的连续区间；超长时保留靠近锚点的一侧。"""
    if n <= 0:
        return 0, -1
    anchor = max(0, min(int(anchor), n - 1))
    target = max(0, min(int(target), n - 1))
    a, b = sorted((anchor, target))
    if b - a + 1 > limit:
        if target >= anchor:
            b = min(n - 1, anchor + limit - 1)
        else:
            a = max(0, anchor - limit + 1)
    return a, b


def union_rect(rects) -> tuple[float, float, float, float]:
    """多个词框的并集，给浮层定位用。"""
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return x0, y0, x1 - x0, y1 - y0


def extract_style(frame, rect):
    """从原像素提取字色/背景/字号/字重。rect 为物理像素 x,y,w,h。"""
    x, y, w, h = rect
    H, W = frame.shape[:2]
    x0, y0 = max(0, x - 3), max(0, y - 3)
    x1, y1 = min(W, x + w + 3), min(H, y + h + 3)
    box = frame[y0:y1, x0:x1].astype(np.int16)
    if box.size == 0:
        return None
    ring = np.concatenate([box[:3].reshape(-1, 4), box[-3:].reshape(-1, 4),
                           box[:, :3].reshape(-1, 4), box[:, -3:].reshape(-1, 4)])
    bg = np.median(ring[:, :3], axis=0)
    inside = frame[y:y + h, x:x + w].astype(np.int16)
    if inside.size == 0:
        return None
    dist = np.linalg.norm(inside[:, :, :3] - bg, axis=2)
    thr = max(40.0, float(dist.max()) * 0.45)
    mask = dist > thr
    fg = np.median(inside[:, :, :3][mask], axis=0) if mask.any() else bg
    density = float(mask.mean())
    return {"fg": (int(fg[0]), int(fg[1]), int(fg[2])),   # BGR
            "bg": (int(bg[0]), int(bg[1]), int(bg[2])),
            "font_px": h * 0.74, "bold": density > 0.30}


def virtual_metrics() -> tuple[int, int, int, int]:
    """虚拟桌面（所有屏幕合起来）的物理原点与尺寸。"""
    u = win32.user32
    return (int(u.GetSystemMetrics(76)), int(u.GetSystemMetrics(77)),
            int(u.GetSystemMetrics(78)), int(u.GetSystemMetrics(79)))


def grab_screen() -> tuple[np.ndarray | None, float]:
    """抓取整个虚拟桌面，返回 (BGRA 物理像素帧, dpr)。

    只抓主屏的话副屏上永远没有译文；dpr 取主屏缩放（混用不同缩放的多屏
    只能近似，底图是按物理像素拼出来的）。
    """
    scr = QGuiApplication.primaryScreen()
    dpr = float(scr.devicePixelRatio() or 1.0) if scr is not None else 1.0
    vx, vy, vw, vh = virtual_metrics()
    if vw <= 0 or vh <= 0:
        return None, dpr
    cap = win32.ScreenCapturer(vw, vh)
    try:
        frame = cap.grab(vx, vy)
    finally:
        cap.close()
    if frame is None:
        return None, dpr
    # cap.grab() 已返回独立副本，这里不再二次拷贝（整屏 4K 帧一份就是几十 MB）
    return frame, dpr


class Membrane(QWidget):
    """全屏透明覆盖窗。native 用 overlay.paint_items；ruby 自绘行间注。"""

    word_clicked = Signal(str, object, str, str)   # word, QRectF, 英文原文行, 本行译文

    def __init__(self):
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                 | Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus)
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setGeometry(QGuiApplication.primaryScreen().virtualGeometry())
        self.regions: list[PeekRegion] = []
        self.mode = "native"
        self.learning = False
        self.vocab_words: set[str] = set()      # 生词高亮：小写词形
        self._press = None                      # (region, word_index)
        self._press_pt = QPointF()
        self._drag = False
        self._sel: list[tuple[str, tuple]] = []  # 拖选中的相邻词
        self._fonts: dict[int, QFont] = {}
        self._hwnd = 0
        self._alpha = 0.0
        self._target = 0.0
        self._last = time.perf_counter()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._step)

    def showEvent(self, e):
        self._hwnd = int(self.winId())
        ex = user32.GetWindowLongW(wintypes.HWND(self._hwnd), GWL_EXSTYLE)
        user32.SetWindowLongW(wintypes.HWND(self._hwnd), GWL_EXSTYLE,
                              ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
        user32.SetWindowPos(wintypes.HWND(self._hwnd), wintypes.HWND(HWND_TOPMOST),
                            0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        win32.exclude_from_capture(self._hwnd)
        self._alpha = 0.0
        self.setWindowOpacity(0.0)
        super().showEvent(e)

    def hideEvent(self, e):
        # 隐藏后不再保留全屏置顶透明窗，定时器也停掉
        self._timer.stop()
        self._alpha = 0.0
        self._target = 0.0
        super().hideEvent(e)

    def set_input_transparent(self, on: bool):
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on)
        ex = user32.GetWindowLongW(wintypes.HWND(self._hwnd), GWL_EXSTYLE)
        if on:
            ex |= WS_EX_TRANSPARENT
        else:
            ex &= ~WS_EX_TRANSPARENT
        user32.SetWindowLongW(wintypes.HWND(self._hwnd), GWL_EXSTYLE, ex)

    def fade_to(self, t: float):
        t = max(0.0, float(t))
        if t > 0 and not self.isVisible():
            self.show()
            self.raise_()
        elif t <= 0 and not self.isVisible():
            return
        self._target = t
        self._last = time.perf_counter()
        if not self._timer.isActive():
            self._timer.start()

    def _step(self):
        now = time.perf_counter()
        dt = now - self._last
        self._last = now
        dur = 0.14 if self._target > self._alpha else 0.12
        step = dt / dur
        self._alpha = (min(self._target, self._alpha + step)
                       if self._alpha < self._target
                       else max(self._target, self._alpha - step))
        self.setWindowOpacity(self._alpha)
        if abs(self._alpha - self._target) < 1e-3:
            self._alpha = self._target
            self.setWindowOpacity(self._alpha)
            self._timer.stop()
            if self._alpha <= 0.001:
                self.hide()

    def set_regions(self, regions: list[PeekRegion]):
        self.regions = regions
        self.update()

    def set_vocab(self, words) -> None:
        """生词本里的词（含变形）→ 行间注上淡黄高亮，读文章时一眼看见。"""
        self.vocab_words = {str(w).strip().lower() for w in words if str(w).strip()}
        self.update()

    @staticmethod
    def _bare(word: str) -> str:
        return word.strip(".,;:!?()[]{}\"'“”‘’·—-").lower()

    def paintEvent(self, _):
        if self._alpha <= 0.001 or not self.regions:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        if self.mode != "native" and self.vocab_words:
            self._paint_vocab(p)
        if self.mode == "native":
            paint_items(p, [r.item for r in self.regions],
                        QRectF(self.rect()), 255, self._fonts)
        else:
            self._paint_ruby(p)
        if self._drag and self._sel:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(206, 74, 50, 64))       # 朱砂选中带
            for _w, wr in self._sel:
                p.drawRoundedRect(QRectF(*wr).adjusted(-1, -1, 1, 1), 3, 3)
        p.end()

    def _paint_vocab(self, p):
        hits = [QRectF(*wr) for r in self.regions for w, wr in r.words
                if self._bare(w) in self.vocab_words]
        if not hits:
            return
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 196, 74, 76))          # 淡琥珀：不抢字，但能扫到
        for rect in hits:
            p.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), 3, 3)
        p.setPen(QPen(QColor(206, 138, 20, 190), 2))  # 再加一道底线，浅底深底都看得见
        for rect in hits:
            p.drawLine(QPointF(rect.left(), rect.bottom() + 1),
                       QPointF(rect.right(), rect.bottom() + 1))

    def _paint_ruby(self, p):
        """行间注：原文保留，译文压在上面一行的位置。

        可读性优先——字号不小于 13px（原先按 0.52 倍缩到 8px，等于看不见），
        并给译文铺一条同底色的半透明圆角衬底：白底深字、深底浅字，
        这样在任何背景上都不靠"描边"硬撑。
        """
        rects = [QRectF(*r.item.rect) for r in self.regions]
        for r, rect in zip(self.regions, rects):
            src_px = r.item.src_px or rect.height() * 0.74
            px = int(round(src_px * 0.82))
            px = max(13, min(px, max(13, int(rect.height() * 1.7))))
            f = QFont("Microsoft YaHei UI")
            f.setPixelSize(px)
            f.setWeight(QFont.Weight.Medium)
            fm = QFontMetricsF(f)
            tw = fm.horizontalAdvance(r.item.text)
            th = fm.height()
            x = rect.left()
            y = rect.top() - th - 2
            if y < 2:
                y = rect.bottom() + 2
            else:
                # 上一行就贴在头顶时，压上去会糊成一片：改放本行下方
                band = QRectF(x, y, tw + 8, th)
                for other in rects:
                    if other is rect:
                        continue
                    if band.intersects(other.adjusted(0, -1, 0, 1)):
                        y = rect.bottom() + 2
                        break
            bg = r.item.bg
            # bg 是 BGR（下一行 QColor 就按 BGR 取），权重要和 overlay.py 一致
            lum = 0.299 * bg[2] + 0.587 * bg[1] + 0.114 * bg[0]
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(bg[2], bg[1], bg[0], 215))
            p.drawRoundedRect(QRectF(x - 3, y - 1, tw + 6, th + 2), 3, 3)
            p.setFont(f)
            p.setPen(QColor(28, 30, 34) if lum > 150 else QColor(240, 242, 246))
            p.drawText(QPointF(x, y + fm.ascent()), r.item.text)

    # ---- 点词 / 滑译 ----
    def _hit(self, pt):
        for r in self.regions:
            for i, (_w, wr) in enumerate(r.words):
                if QRectF(*wr).contains(pt):
                    return r, i
        return None

    def _update_selection(self, pt: QPointF):
        if self._press is None:
            return
        reg, i0 = self._press
        best, best_d = None, float("inf")
        for i, (_w, wr) in enumerate(reg.words):
            rect = QRectF(*wr)
            dx = 0.0 if rect.left() <= pt.x() <= rect.right() else min(
                abs(pt.x() - rect.left()), abs(pt.x() - rect.right()))
            dy = 0.0 if rect.top() <= pt.y() <= rect.bottom() else min(
                abs(pt.y() - rect.top()), abs(pt.y() - rect.bottom()))
            d = dx + dy * 2                  # 换行代价加倍：优先同一行
            if d < best_d:
                best, best_d = i, d
        if best is None:
            return
        a, b = clamp_range(i0, best, len(reg.words))
        self._sel = list(reg.words[a:b + 1])

    def _reset_press(self):
        self._press = None
        self._drag = False
        self._sel = []
        if QWidget.mouseGrabber() is self:
            self.releaseMouse()

    def mousePressEvent(self, e):
        if not self.learning or e.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(e)
        self._press = self._hit(e.position())
        self._press_pt = e.position()
        self._drag = False
        self._sel = []
        if self._press is not None:
            self.grabMouse()                 # 拖到屏幕边缘也不丢 release
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._press is None:
            return super().mouseMoveEvent(e)
        if not self._drag:
            if (e.position() - self._press_pt).manhattanLength() < DRAG_THRESHOLD:
                return
            self._drag = True
        self._update_selection(e.position())
        self.update()

    def mouseReleaseEvent(self, e):
        if not self.learning:
            return super().mouseReleaseEvent(e)
        if self._press is not None:
            if self._drag and self._sel:
                words = [w for w, _ in self._sel]
                text = " ".join(words)
                reg = self._press[0]
                self.word_clicked.emit(text, QRectF(*union_rect([r for _, r in self._sel])),
                                       reg.src, reg.item.text)
            elif not self._drag:
                reg, idx = self._press
                if 0 <= idx < len(reg.words):
                    w, wr = reg.words[idx]
                    self.word_clicked.emit(w, QRectF(*wr), reg.src, reg.item.text)
            self._reset_press()
            self.update()
            return
        super().mouseReleaseEvent(e)


class PeekController(QObject):
    """管理膜的开关、按住触发、构建管线。挂在主应用同一个 TranslateService 上。

    线程模型（有意固定）：
      * 抓屏在主线程（ScreenCapturer 内部自建 DC，~40ms）；
      * OCR 与翻译在单个常驻工作线程（WindowsOcr 的 COM 会话绑定该线程，
        不能每帧换线程，否则会挂起或失败）；
      * 结果经 Qt 队列信号回主线程渲染。
    """

    status = Signal(str)
    built = Signal(object)        # (regions, tim)
    partial = Signal(object)      # 流式：已就绪的 PeekRegion 列表（可能不完整）
    captured = Signal(object)     # 改键录制完成：{'kind','vk'|'button'}
    live_pressed = Signal()       # 按键触发模式：触发键按下
    live_released = Signal()      # 按键触发模式：触发键松开

    def __init__(self, service, target_lang_get):
        super().__init__()
        self.service = service
        self.target_lang_get = target_lang_get
        self.mem = Membrane()
        self._ocr: WindowsOcr | None = None
        self._hook = None
        self._proc = None
        self._mouse_hook = None
        self._mouse_proc = None
        self._trigger = dict(DEFAULT_TRIGGER)
        self._recording = False
        self._enabled = False
        self._holding = False
        self._live_armed = False
        self._live_holding = False
        self._f8_down = False
        # 普通键盘触发用轮询 GetAsyncKeyState，不再装全局键盘钩子：
        # 低层键盘钩子会让每一次按键都同步进 Python 回调，游戏/打字时掉帧。
        self._key_timer = QTimer(self)
        self._key_timer.setInterval(25)
        self._key_timer.timeout.connect(self._poll_key)
        self.built.connect(self._on_built)
        self.partial.connect(self._on_partial)
        self.mem.word_clicked.connect(self._on_word)
        self._word_handler = None
        # 工作线程与任务槽
        self._job: tuple | None = None
        self._job_lock = threading.Lock()
        self._job_event = threading.Event()
        self._pending_refresh = False
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._manual = False
        self._last_event_refresh = 0.0

    # ---- 生命周期 ----
    def set_enabled(self, on: bool):
        if on == self._enabled:
            return
        self._enabled = on
        if on:
            win32.set_dpi_awareness()
            # 膜改为按需显示：不再一勾选就把全屏置顶透明窗 show 出来，
            # 只有真正译出内容（或学习模式）才显示，空闲时零窗口、零合成开销。
            self._sync_hooks()
            self.status.emit(f"翻译膜已开启：按住{trigger_label(self._trigger)}译当前屏幕")
        else:
            self._holding = False
            self._sync_hooks()
            self.mem.hide()
            self.status.emit("翻译膜已关闭")

    def set_live_armed(self, on: bool) -> None:
        """按键触发模式：实时页运行时武装触发键；触发键只发 live 信号，不碰翻译膜。"""
        on = bool(on)
        if on == self._live_armed:
            return
        self._live_armed = on
        self._live_holding = False
        if on:
            win32.set_dpi_awareness()
            self._holding = False
            if not self.mem.learning:
                self.mem.hide()      # 触发键让位给实时页，膜先收起
        self._sync_hooks()

    # ---- 触发键 ----
    def trigger(self) -> dict:
        return dict(self._trigger)

    def set_trigger(self, raw) -> dict:
        """换触发键：立刻按新绑定重装钩子；返回规范化后的绑定。"""
        tr = normalize_trigger(raw)
        self._trigger = tr
        self._sync_hooks()
        self.status.emit(f"触发键：{trigger_label(tr)}")
        return tr

    def begin_capture(self) -> None:
        """录制下一枚按键 / 鼠标侧键。膜没开也临时装钩子，录完自动卸。"""
        self._recording = True
        self._sync_hooks()
        self.status.emit("请按下要用的触发键（键盘任意键或鼠标侧键）…")

    def end_capture(self) -> None:
        if not self._recording:
            return
        self._recording = False
        self._sync_hooks()
        self.status.emit("已取消改键")

    def capturing(self) -> bool:
        return self._recording

    def set_learning(self, on: bool):
        self.mem.learning = on
        self.mem.setCursor(Qt.CursorShape.PointingHandCursor if on
                           else Qt.CursorShape.ArrowCursor)
        if on:
            self.mem.mode = "ruby"
            self.mem.show()
            self.mem.set_input_transparent(False)
            self.refresh()
            self.mem.fade_to(1.0)
            self.status.emit("学习模式：点词查词典")
        else:
            self.mem.set_input_transparent(True)
            self.mem.fade_to(0.0)

    def set_word_handler(self, fn):
        self._word_handler = fn

    def _on_word(self, word, rect, src="", translated=""):
        if self._word_handler:
            # 膜上的词是膜自己的局部坐标；膜铺满虚拟桌面时原点可能为负，
            # 不换算成全局坐标，词卡会被摆到别的屏幕上去。
            g = self.mem.geometry().topLeft()
            self._word_handler(word, rect.translated(g.x(), g.y()), src, translated)

    def toggle_mode(self):
        self.mem.mode = "ruby" if self.mem.mode == "native" else "native"
        self.mem.update()
        self.status.emit(f"呈现：{'行间注' if self.mem.mode == 'ruby' else '原生覆盖'}")

    # ---- 钩子 ----
    def _sync_hooks(self) -> None:
        """按「是否录制」「是否启用/武装」「触发类型」决定装哪一路钩子。

        普通键盘触发不装全局键盘钩子，改用 25ms 定时轮询 GetAsyncKeyState；
        低层键盘钩子只在录制改键时临时装（要读到任意键）。鼠标钩子只在鼠标
        侧键触发（或录制）时装，用来吞掉后退/前进。
        """
        active = self._enabled or self._live_armed
        need_kb_hook = self._recording
        need_ms = self._recording or (
            active and self._trigger["kind"] == "mouse")
        need_poll = active and not self._recording
        if need_kb_hook and self._hook is None:
            self._install_keyboard_hook()
        elif not need_kb_hook and self._hook is not None:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
            self._proc = None
        if need_ms and self._mouse_hook is None:
            self._install_mouse_hook()
        elif not need_ms and self._mouse_hook is not None:
            user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
            self._mouse_proc = None
        if need_poll and not self._key_timer.isActive():
            self._key_timer.start()
        elif not need_poll and self._key_timer.isActive():
            self._key_timer.stop()
            self._f8_down = False

    def _poll_key(self) -> None:
        """轮询触发键边沿（GUI 线程，25ms）。键盘触发键与 F8 切换呈现都在这里。"""
        if self._recording:
            return
        tr = self._trigger
        if tr["kind"] == "key":
            down = key_down(int(tr["vk"]))
            if self._live_armed:
                if down and not self._live_holding:
                    self._live_holding = True
                    self.live_pressed.emit()
                elif not down and self._live_holding:
                    self._live_holding = False
                    self.live_released.emit()
            elif self.mem.learning:
                if self._holding:
                    self._release()
            elif self._enabled:
                if down and not self._holding:
                    self._press()
                elif not down and self._holding:
                    self._release()
        f8 = key_down(VK_F8)
        if f8 and not self._f8_down:
            self.toggle_mode()
        self._f8_down = f8

    def _install_keyboard_hook(self):
        """只用于改键录制：需要读任意一枚键盘按键。"""
        @HOOKPROC
        def hook(nCode, wParam, lParam):
            if nCode >= 0 and self._recording and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                self._finish_capture({"kind": "key", "vk": int(kb.vkCode)})
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._proc = hook            # 保存引用：回调不能先被 GC
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook, None, 0)

    def _install_mouse_hook(self):
        @HOOKPROC
        def hook(nCode, wParam, lParam):
            if nCode >= 0 and wParam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
                ms = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                btn = (int(ms.mouseData) >> 16) & 0xFFFF
                if self._recording and wParam == WM_XBUTTONDOWN:
                    self._finish_capture({"kind": "mouse", "button": btn})
                    return 1                     # 录制时吞掉，别让浏览器乱跳
                if (self._trigger["kind"] == "mouse" and btn == self._trigger["button"]
                        and (self._live_armed or not self.mem.learning)):
                    if self._live_armed:
                        if wParam == WM_XBUTTONDOWN and not self._live_holding:
                            self._live_holding = True
                            self.live_pressed.emit()
                        elif wParam == WM_XBUTTONUP and self._live_holding:
                            self._live_holding = False
                            self.live_released.emit()
                        return 1                 # 吞掉：侧键不再执行后退/前进
                    if self._enabled:
                        if wParam == WM_XBUTTONDOWN and not self._holding:
                            self._press()
                        elif wParam == WM_XBUTTONUP:
                            self._release()
                        return 1                 # 吞掉：侧键用作触发时不再执行后退/前进
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._mouse_proc = hook
        self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, hook, None, 0)

    def _press(self):
        self._holding = True
        # 钩子回调里只做标记：整屏抓取起步就是几十毫秒，低层钩子回调超时
        # 会被系统直接摘掉钩子（触发键从此失灵），还会拖慢全局输入。
        QTimer.singleShot(0, self.refresh)

    def _release(self):
        self._holding = False
        self._manual = False
        self.mem.fade_to(0.0)

    def _finish_capture(self, tr: dict) -> None:
        """在钩子回调里只做标记，信号与重装钩子都推迟一拍，避免回调内自我卸载。"""
        self._recording = False
        QTimer.singleShot(0, self, lambda: self.captured.emit(tr))
        QTimer.singleShot(0, self._sync_hooks)

    # ---- 构建管线 ----
    def refresh_if_holding(self, min_interval: float = 0.3) -> bool:
        """UIA 文本事件驱动的刷新：只在按住时刷，并限流。

        一次编辑就会连发好几条 TextChanged，每条都整屏抓取 + OCR 会把主线程
        和工作线程都占满。返回是否真的触发了刷新。
        """
        if not self._holding:
            return False
        now = time.monotonic()
        if now - self._last_event_refresh < min_interval:
            return False
        self._last_event_refresh = now
        self.refresh()
        return True

    def refresh(self, manual: bool = False):
        """只登记一次刷新请求；抓屏与 OCR 全在工作线程完成。

        整虚拟桌面抓取 40ms 起步（多屏 4K 上百毫秒），以前在调用线程直接
        grab_screen()——_press 的 singleShot 回调就在 GUI 线程，等于每按一次
        触发键界面卡一下。这里只置标志并唤醒 worker。
        """
        self._manual = manual
        with self._job_lock:
            self._pending_refresh = True
        self._ensure_worker()
        self._job_event.set()

    def _grab_job(self):
        """抓整虚拟桌面并组装 (frame, dpr, foreground_box)；仅工作线程调用。"""
        frame, dpr = grab_screen()
        if frame is None:
            self.status.emit("抓屏失败：拿不到屏幕画面")
            return None
        return (frame, dpr, self._frame_foreground())

    @staticmethod
    def _frame_foreground() -> tuple[int, int, int, int] | None:
        """前台窗口在底图坐标系里的矩形：GetWindowRect 给的是全局物理坐标。"""
        box = foreground_rect()
        if box is None:
            return None
        vx, vy, _, _ = virtual_metrics()
        return (box[0] - vx, box[1] - vy, box[2], box[3])

    def _ensure_worker(self):
        if self._stop.is_set():
            self._stop.clear()
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._loop, daemon=True, name="peek-build")
            self._worker.start()

    def _loop(self):
        while not self._stop.is_set():
            self._job_event.wait(0.4)
            self._job_event.clear()
            with self._job_lock:
                job = self._job
                self._job = None
                want = self._pending_refresh
                self._pending_refresh = False
            if self._stop.is_set():
                break
            if job is None and want:
                try:
                    job = self._grab_job()
                except Exception as exc:
                    self.status.emit(f"抓屏失败：{exc}")
                    job = None
            if job is None:
                continue
            try:
                regions, tim = self._build(*job)
            except Exception as exc:
                regions, tim = [], {"error": f"{type(exc).__name__}: {exc}"}
            self.built.emit((regions, tim))

    def _build(self, frame, dpr, fg_box=None):
        if self._ocr is None:
            self._ocr = WindowsOcr("en-US")   # 必须在本线程创建
        tim = {}
        t0 = time.perf_counter()
        lines = self._ocr.recognize_bgra(frame, origin=(0, 0))
        tim["ocr_ms"] = (time.perf_counter() - t0) * 1000
        keep = []
        for ln in lines:
            txt = clean_text(ln.text, 300)
            if not looks_meaningful(txt) or len(txt) < 3:
                continue
            if ln.rect[3] < 6:                # 6px 以下的碎字，读了也是噪声
                continue
            if target_lang(txt) == "en":      # 已是中文
                continue
            keep.append((txt, ln))
        # 先译你正在看的那个窗口：流式输出按此顺序出，首屏不必等整屏译完。
        if fg_box:
            keep.sort(key=lambda p: (0 if _inside(p[1].rect, fg_box) else 1,
                                     p[1].rect[1], p[1].rect[0]))
        else:
            keep.sort(key=lambda p: (p[1].rect[1], p[1].rect[0]))
        keep = keep[:140]                     # 上限：整屏噪声再多也 bounded
        d = dpr or 1.0
        # 同一屏里重复文案很多（菜单项、按钮、表头）：只翻一次，回填到每一处。
        uniq: list[str] = []
        seen: dict[str, int] = {}
        idx_of: list[int] = []
        for txt, _ln in keep:
            ui = seen.get(txt)
            if ui is None:
                ui = len(uniq)
                seen[txt] = ui
                uniq.append(txt)
            idx_of.append(ui)

        def make_region(i: int, tr: str) -> PeekRegion | None:
            src, ln = keep[i]
            if not tr or tr == src:
                return None
            st = extract_style(frame, ln.rect)
            if st is None:
                return None
            x, y, w, h = ln.rect
            item = OverlayItem(rid=i, rect=(x / d, y / d, w / d, h / d), text=tr,
                               fg=st["fg"], bg=st["bg"], rev=1,
                               src_px=st["font_px"] / d)
            words = [(wt, (wx / d, wy / d, ww / d, wh / d))
                     for wt, (wx, wy, ww, wh) in ln.words]
            return PeekRegion(item=item, words=words, src=src)

        # 流式上屏：每译完一行就归位，按 50ms 节流推给主线程。首屏从"整批译完"
        # （实测 1–3s）提前到第一行就绪（约 0.3–0.5s），后面持续补齐。
        partial: dict[int, PeekRegion] = {}
        last = [0.0]

        def push(force: bool = False):
            now = time.perf_counter()
            if not force and now - last[0] < 0.05:
                return
            last[0] = now
            self.partial.emit([partial[k] for k in sorted(partial)])

        def on_line(ui: int, val: str):
            tr = (val or "").strip()
            if not tr:
                return
            for i, j in enumerate(idx_of):
                if j == ui:
                    reg = make_region(i, tr)
                    if reg is not None:
                        partial[i] = reg
            push()

        allow_multi = getattr(self.service, "primary", None) is not None
        t0 = time.perf_counter()
        trans = []
        if uniq:
            trans = self.service.translate(uniq, self.target_lang_get(),
                                           on_line=on_line, allow_multi=allow_multi)
        tim["translate_ms"] = (time.perf_counter() - t0) * 1000

        regions: list[PeekRegion] = []
        # 最终一致化：以 translate 的完整返回为准重建（流式可能漏行或顺序不齐）
        for i, (src, ln) in enumerate(keep):
            ui = idx_of[i]
            tr = trans[ui] if ui < len(trans) else ""
            reg = make_region(i, tr or "")
            if reg is not None:
                regions.append(reg)
        tim["lines"] = len(regions)
        tim["total_ms"] = tim["ocr_ms"] + tim["translate_ms"]
        tim["unique"] = len(uniq)
        return regions, tim

    def _want_show(self) -> bool:
        """松手后到达的译文不许把膜再弹出来；按键触发模式下膜完全让位。"""
        if self._live_armed:
            return False
        return self._holding or self.mem.learning or getattr(self, "_manual", False)

    def _on_partial(self, regions):
        """流式首屏：第一行译好就淡入，不等整批。"""
        if not regions:
            return
        self.mem.set_regions(regions)
        if self.mem._target <= 0.0 and self._want_show():
            self.mem.fade_to(1.0)
            self.status.emit(f"已译 {len(regions)} 处 · 正在补齐…")

    def _on_built(self, payload):
        regions, tim = payload
        if "error" in tim:
            self.status.emit(f"翻译膜刷新失败：{tim['error']}")
            return
        self.mem.set_regions(regions)
        if self._want_show():
            self.mem.fade_to(1.0)
        self.status.emit(f"已译 {tim.get('lines', 0)} 处 · {tim.get('total_ms', 0):.0f}ms")

    def shutdown(self):
        self._recording = False
        self._enabled = False
        self._live_armed = False
        self._live_holding = False
        self._key_timer.stop()
        self._sync_hooks()
        self._stop.set()
        self._job_event.set()
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=2.0)
        self.mem.hide()
        if self._ocr:
            self._ocr.close()
            self._ocr = None