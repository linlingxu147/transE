"""覆盖层：置顶、透明、鼠标穿透的渲染窗口。

绘制逻辑抽成模块级 paint_items()，GIF/单测/离屏合成都能复用同一套排版。
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import win32

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080

# hwnd 是 64 位句柄：不声明 argtypes，ctypes 会按默认 c_int 截断，把窗口样式
# 打到别的窗口上（或直接失败）——win32.py 里同样的调用都显式声明了类型。
_user32 = ctypes.windll.user32
_user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
_user32.SetWindowLongW.restype = ctypes.c_long

FONT_FAMILY = "Microsoft YaHei UI"


@dataclass
class OverlayItem:
    rid: int
    rect: tuple[int, int, int, int]   # 逻辑像素（相对覆盖窗）
    text: str
    fg: tuple                          # BGR
    bg: tuple                          # BGR
    rev: int
    patch: QImage | None = None
    src_px: float = 0.0   # 原文字号；>0 时译文继承它，仅溢出才缩
    style_rev: int = 0    # 底衬/字色/贴片重采样代数（与 store.Region 对应）


def bgra_to_qimage(arr: np.ndarray | None) -> QImage | None:
    if arr is None:
        return None
    a = np.ascontiguousarray(arr)
    h, w = a.shape[:2]
    if a.shape[2] == 3:
        a = np.dstack([a, np.full((h, w, 1), 255, np.uint8)])
    img = QImage(a.data, w, h, 4 * w, QImage.Format_ARGB32)
    return img.copy()  # 脱离 numpy 缓冲区


def _make_font(px: int) -> QFont:
    f = QFont(FONT_FAMILY)
    f.setPixelSize(px)
    return f


def cover_of(rect) -> QRect:
    """底衬实际外扩范围。绘制与脏区计算必须共用同一公式：
    脏区外扩若小于底衬外扩，多行段落的高底衬会被脏区边界裁切，
    擦除时也会留下几像素宽的残条（看起来就是一条横线）。"""
    x, y, w, h = rect
    ex = max(4, int(h * 0.15))
    ey = max(3, int(h * 0.12))
    return QRect(x - ex, y - ey, w + 2 * ex, h + 2 * ey)


def _fit_px(text: str, w: float, h: float, cache: dict[int, QFont],
            cap: int | None = None) -> int:
    # cap 给定（继承原文字号）时以它为上限：字号默认=原文，只有放不下才向下缩；
    # 不给 cap 时退化为旧的"能放多大放多大"（上限 h*0.94）。
    lo, hi = 7, cap if cap is not None else max(8, int(h * 0.94))
    hi = max(lo, hi)
    best = lo
    while lo <= hi:
        mid = (lo + hi) // 2
        font = cache.get(mid)
        if font is None:
            font = _make_font(mid)
            cache[mid] = font
        fm = QFontMetricsF(font)
        br = fm.boundingRect(QRectF(0, 0, w, h), int(Qt.TextWordWrap | Qt.AlignLeft), text)
        if br.height() <= h + 1.5 and br.width() <= w + 2.0:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _drop_overlapping(items: list[OverlayItem], ratio: float = 0.2) -> list[OverlayItem]:
    """剔除互相重叠的条目，保证任意两条译文不会叠在同一处。

    上游（行/段落重组、区域管理）已经各自防过一轮，但 OCR 偶尔会把整行连同
    邻列识别成一个框，滚动时也可能留下位置错位的旧区域——这些都会绕过上游
    的检查。叠字比少画一条更难读，所以这里做最后一道仲裁：按优先级贪心保留
    （rev 新的优先，其次面积大的），与已保留项重叠超过 ratio（占较小者的比例）
    的直接丢弃。
    """
    if len(items) < 2:
        return items
    ordered = sorted(items, key=lambda it: (-it.rev, -(it.rect[2] * it.rect[3]),
                                           it.rect[1], it.rect[0]))
    kept: list[OverlayItem] = []
    for it in ordered:
        x, y, w, h = it.rect
        area = max(1, w * h)
        clash = False
        for k in kept:
            kx, ky, kw, kh = k.rect
            iw = min(x + w, kx + kw) - max(x, kx)
            ih = min(y + h, ky + kh) - max(y, ky)
            if iw <= 0 or ih <= 0:
                continue
            if iw * ih > ratio * min(area, max(1, kw * kh)):
                clash = True
                break
        if not clash:
            kept.append(it)
    return kept


def _opacity(opacity_bg: int) -> int:
    """把用户设的整体不透明度换算成 0–255，留个下限免得贴条彻底消失。"""
    return max(24, min(255, int(opacity_bg * 0.93)))


def _warm_plate(alpha: int) -> QColor:
    """贴条底色：--slip 暖炭。"""
    return QColor(23, 19, 14, max(0, min(255, alpha)))


def _warm_bg(bgr: tuple, alpha: int) -> QColor:
    """底衬往暖炭那头拉一点。

    原实现直接取被覆盖像素的颜色，颜色上跟原图完全一致，但整块贴条读不出
    「这是贴上去的」；全换成暖炭又会盖住原文的版面感。取中间：保持原底明度，
    只把色相往 --slip 走三成。
    """
    b, g, r = bgr[0], bgr[1], bgr[2]
    wr, wg, wb = 23, 19, 14          # --slip 的 RGB
    k = 0.08
    return QColor(int(r + (wr - r) * k), int(g + (wg - g) * k),
                  int(b + (wb - b) * k), alpha)


def paint_items(painter: QPainter, items: list[OverlayItem], ev_rect: QRectF,
                opacity_bg: int = 255, font_cache: dict | None = None,
                draw_patch: bool = True, skin: str = "slip") -> None:
    """皮肤：slip=暖炭贴条（默认，最像「贴上去的」）/ glass=薄一层暖炭 /
    minimal=不铺底，只换字（对版面改动最小）。"""
    cache = font_cache if font_cache is not None else {}
    # 仲裁必须按全集算：只按本次脏区里的条目算，局部重绘会把被高 rev 条目
    # 挤掉的译文重新画出来，与旁边那条叠在一起。
    kept = _drop_overlapping([it for it in items if it.text])
    visible = [it for it in kept if QRectF(*it.rect).intersects(ev_rect)]

    # 第一遍：只铺底衬。底衬外扩后难免与相邻行交叠，若"底衬+文字"逐条画，
    # 后一条的底衬会盖住前一条已画好的字（译文相互遮挡）。先把所有底衬铺完，
    # 第二遍再统一画字，任何底衬都不可能再压到译文上。
    for it in visible:
        rect = QRectF(*it.rect)
        # 外扩量按行高比例取（约 0.15×行高），盖住字形抗锯齿边缘与上下伸部，
        # 否则 bbox 贴字太紧会留一圈残影；外扩同时保证圆角不切到原文像素。
        cover = QRectF(cover_of(it.rect))
        if draw_patch and it.patch is not None and not it.patch.isNull():
            painter.drawImage(cover, it.patch)
        elif skin == "minimal":
            continue          # 极简：不铺底，原文一字不动，只在上面换字
        elif skin == "glass":
            # 块底：暖炭半透明，原图还透出来。压在游戏/视频上有存在感，
            # 压在正文上会挡阅读，所以不做默认。
            alpha = int(_opacity(opacity_bg) * 0.62)
            painter.setBrush(_warm_plate(alpha))
            painter.setPen(QPen(QColor(59, 51, 40, 110), 1))
            painter.drawRoundedRect(cover, 3, 3)
        else:
            # 替换式（默认）：用采到的原底色把原文盖掉，再画译文——
            # 这是这个工具的核心观感，贴条不能做成黑底块，否则整页正文变成
            # 一排排黑条，读不下去。暖色只提一点点，保证缝看不出来。
            alpha = int(_opacity(opacity_bg) * 0.97)
            painter.setBrush(_warm_bg(it.bg, alpha))
            painter.setPen(QPen(QColor(59, 51, 40, 90), 1))
            painter.drawRoundedRect(cover, 3, 3)

    # 第二遍：只画文字（含低对比底上的描边阴影）。
    for it in visible:
        rect = QRectF(*it.rect)
        cap = round(it.src_px) if it.src_px > 0 else None
        px = _fit_px(it.text, rect.width(), rect.height(), cache, cap=cap)
        painter.setFont(cache[px])

        fg = it.fg
        color = QColor(fg[2], fg[1], fg[0])
        lum = 0.299 * it.bg[2] + 0.587 * it.bg[1] + 0.114 * it.bg[0]
        if skin == "glass":
            # 半透明暖炭底：字必须走暖白，跟随原文会在暗底上读不清
            color = QColor(247, 242, 232)
        else:
            # 替换式 / 只换字：沿用采样字色，只在极端情况兜底
            if lum > 150 and color.lightness() > 150:
                color = QColor(24, 24, 24)
            elif lum < 90 and color.lightness() < 90:
                color = QColor(238, 238, 238)
            if skin == "minimal" and 70 <= lum <= 165:
                painter.setPen(QColor(0, 0, 0, 110))
                painter.drawText(rect.translated(0, 1),
                                 int(Qt.AlignLeft | Qt.AlignVCenter | Qt.TextWordWrap),
                                 it.text)

        painter.setPen(color)
        painter.drawText(rect, int(Qt.AlignLeft | Qt.AlignVCenter | Qt.TextWordWrap), it.text)


class Overlay(QWidget):
    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._items: list[OverlayItem] = []
        self._fonts: dict[int, QFont] = {}
        self._protected = False
        self.opacity_bg = 255
        self.skin = "slip"          # slip / glass / minimal，见 paint_items

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if not self._protected:
            hwnd = int(self.winId())
            win32.exclude_from_capture(hwnd)
            try:
                ex = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                _user32.SetWindowLongW(
                    hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
                )
            except Exception:
                pass
            else:
                # 只有真的设上了才算"保护过"：失败仍置位的话，下一次 showEvent
                # 不会再试，这一层就永远没有 NOACTIVATE/TOOLWINDOW
                self._protected = True

    def set_capturable(self, on: bool) -> None:
        """暂停时放开抓屏排除，好让系统截图拍得到译文。

        运行中必须保持排除：否则 OCR 会抓到这一层渲染的中文，与原文不符
        → 判脏 → 再翻一遍 → 自我循环。所以只在捕获循环停住时调用。
        """
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if on:
            win32.allow_capture(hwnd)
            self._protected = False      # 下次 show 时重新排除
        else:
            win32.exclude_from_capture(hwnd)
            self._protected = True

    def set_items(self, items: list[OverlayItem]) -> None:
        old = {i.rid: i for i in self._items}
        new = {i.rid: i for i in items}
        dirty = QRect()
        changed = False

        def mark(r: QRect) -> None:
            nonlocal dirty
            dirty = r if dirty.isNull() else dirty.united(r)

        for rid, it in new.items():
            o = old.get(rid)
            if (o is None or o.text != it.text or o.rect != it.rect
                    or o.rev != it.rev or o.style_rev != it.style_rev):
                # style_rev：文字不变但底衬/字色/贴片重采样过（主题切换、
                # hover 高亮、斑马纹重绘），rev 不变也必须重绘，否则旧贴片残留。
                changed = True
                mark(cover_of(it.rect))
                # 移动/改字的区域：旧位置同样要擦。只标新 rect 会让滚动前的
                # 译文以残影形式留在 backing store 里，与新译文相互遮挡。
                if o is not None:
                    mark(cover_of(o.rect))
        for rid, o in old.items():
            if rid not in new:
                changed = True
                mark(cover_of(o.rect))

        # 仲裁结果变了（被新来的高 rev 条目挤掉，或从被挤掉变成保留）也要重绘：
        # 条目本身没变，不标脏区的话旧译文会以残影留在 backing store 里。
        was = {i.rid for i in _drop_overlapping([i for i in self._items if i.text])}
        now = {i.rid for i in _drop_overlapping([i for i in items if i.text])}
        for rid in was ^ now:
            it = new.get(rid) or old.get(rid)
            if it is not None:
                changed = True
                mark(cover_of(it.rect))

        self._items = items
        if changed:
            # 脏区过大时局部重绘反而更慢（多次 clipped paint），直接整窗刷。
            if (dirty.isNull()
                    or dirty.width() >= self.width() * 0.7
                    or dirty.height() >= self.height() * 0.7):
                self.update()
            else:
                self.update(dirty)

    def clear_items(self) -> None:
        if self._items:
            self._items = []
            self.update()

    def paintEvent(self, event):  # noqa: N802
        if not self._items:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        paint_items(painter, self._items, QRectF(event.rect()), self.opacity_bg,
                    self._fonts, skin=self.skin)
        painter.end()
