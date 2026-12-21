"""实时翻译的区域框：一条虚线边 + 四角角标 + 可拖动、可缩放的尺寸标签。

为什么不复用覆盖层：`Overlay` 是 `WindowTransparentForInput`，一个鼠标事件都
收不到；框必须能拖。

**命中测试的真实机制（实测，别想当然）**：Qt 在 Windows 上用逐像素 alpha 的
分层窗合成，alpha=0 的像素**根本不属于这个窗口**——鼠标消息直接落到下面的
窗口，连 `WM_NCHITTEST` 都不发。这条正好白送"框内点击穿透"：框里什么都不画，
用户就能照常点下层界面。

反过来说，`WM_NCHITTEST` 返回 `HTTRANSPARENT` 在**跨进程**时不会把点击转给
下面的窗口，只会把这一下吞掉（探针实测：下层什么都没收到）。所以可拖的 8px
边带必须**画出来**——用 alpha=1 填一层，肉眼看不见，但已经算窗口的一部分。
`nativeEvent` 里保留 HTTRANSPARENT 只是兜底：真被命中到不该命中的点，宁可
穿透也别吞掉点击。

两条硬约束：
  * 框必须对抓屏隐身（`WDA_EXCLUDEFROMCAPTURE`），否则虚线会被 OCR 当成
    笔画，贴着字就是一堆噪声；
  * 拖的过程中只动框，不碰流水线——每移动 1px 就清一次译文，画面会一直黑。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import win32
from .ui_kit import FONT_MONO
from .uia_text import to_logical

WM_NCHITTEST = 0x0084
HTTRANSPARENT = -1
HTCLIENT = 1

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080

BAND = 8            # 边缘可拖宽度（逻辑像素）
CHIP_H = 20         # 尺寸标签高度
CLOSE_W = 16        # 标签里的关闭格
GRIP_W = 9          # 标签左侧的抓握点
TOP = CHIP_H + 5    # 窗口在框上方多出来的空间，放标签用

MIN_W, MIN_H = 160, 80

FRAME = "#F07A3C"   # 亮橙：在暗色画面和亮色画面上都能立住
SHADOW = (0, 0, 0, 130)
PLATE = (23, 19, 14, 210)
HIT_ALPHA = 1       # 边带这一层填色：看不见，但让系统把这 8px 认成窗口

_user32 = ctypes.windll.user32
# hwnd 是 64 位句柄：不声明 argtypes 会按 c_int 截断，样式打到别的窗口上
_user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
_user32.SetWindowLongW.restype = ctypes.c_long

_CURSORS = {
    "l": Qt.SizeHorCursor, "r": Qt.SizeHorCursor,
    "t": Qt.SizeVerCursor, "b": Qt.SizeVerCursor,
    "tl": Qt.SizeFDiagCursor, "br": Qt.SizeFDiagCursor,
    "tr": Qt.SizeBDiagCursor, "bl": Qt.SizeBDiagCursor,
    "chip": Qt.SizeAllCursor,
}


class RegionFrame(QWidget):
    """框选结果的可见形态。几何以"框矩形"为准，窗口自己多留一条标签位。"""

    committed = Signal(QRect)        # 拖完/缩完的框矩形（全局逻辑坐标）
    close_requested = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self._box = QRect(0, 0, MIN_W, MIN_H)
        self._drag = ""              # "" / move / l r t b tl tr bl br
        self._press: QPoint | None = None
        self._box0 = QRect()
        self._active = False         # 拖动中：边框由虚线变实线
        self._armed_close = False
        self._protected = False
        self._font = QFont(FONT_MONO)
        self._font.setPixelSize(11)

    # ---------------- 几何 ----------------
    def box_rect(self) -> QRect:
        """框本身的矩形（全局逻辑坐标），不含标签占位。"""
        return QRect(self._box)

    def set_box_rect(self, rect: QRect) -> None:
        r = QRect(rect).normalized()
        if r.width() < MIN_W:
            r.setWidth(MIN_W)
        if r.height() < MIN_H:
            r.setHeight(MIN_H)
        self._box = r
        self._apply_geometry()

    def _apply_geometry(self) -> None:
        # 上方多留 TOP：标签压在框外面，不遮住要翻译的那一行字
        self.setGeometry(QRect(self._box.x(), self._box.y() - TOP,
                               self._box.width(), self._box.height() + TOP))

    def _box_local(self) -> QRect:
        return QRect(0, TOP, self.width(), max(1, self.height() - TOP))

    def _chip_in_local(self) -> QRect:
        w = (GRIP_W + 6 + self._chip_text_w() + 6 + CLOSE_W + 8)
        g = self.geometry().top()
        scr = self.screen() or QGuiApplication.primaryScreen()
        top = scr.geometry().top() if scr is not None else 0
        # 框贴着屏幕上沿时标签没地方放：落到框内侧，宁可压一点内容也不能看不见
        y = 1 if g < top + 1 else 0
        return QRect(BAND, y, w, CHIP_H)

    def _chip_text_w(self) -> int:
        return QFontMetrics(self._font).horizontalAdvance(self._chip_text())

    def _chip_text(self) -> str:
        return f"{self._box.width()} × {self._box.height()}"

    def _close_local(self) -> QRect:
        c = self._chip_in_local()
        return QRect(c.right() - CLOSE_W - 2, c.top(), CLOSE_W, c.height())

    # ---------------- 命中 ----------------
    def _hit(self, pos: QPoint) -> str:
        """局部坐标 → 命中区。空串表示穿透到下层窗口。"""
        if self._close_local().contains(pos):
            return "close"
        if self._chip_in_local().contains(pos):
            return "chip"
        b = self._box_local()
        if not b.contains(pos):
            return ""
        x, y = pos.x(), pos.y()
        left = x - b.left() < BAND
        right = b.right() - x < BAND
        top = y - b.top() < BAND
        bottom = b.bottom() - y < BAND
        if left and top:
            return "tl"
        if right and top:
            return "tr"
        if left and bottom:
            return "bl"
        if right and bottom:
            return "br"
        if left:
            return "l"
        if right:
            return "r"
        if top:
            return "t"
        if bottom:
            return "b"
        return ""

    def _hit_at_physical(self, px: int, py: int) -> str:
        lx, ly = to_logical(px, py)
        return self._hit(self.mapFromGlobal(QPoint(lx, ly)))

    # ---------------- Win32 ----------------
    def nativeEvent(self, event_type, message):  # noqa: N802
        """中间区域一律 HTTRANSPARENT：框只"占"四条边和标签。"""
        if event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
            except Exception:
                return super().nativeEvent(event_type, message)
            if msg.message == WM_NCHITTEST:
                x = ctypes.c_short(msg.lParam & 0xFFFF).value
                y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                if self._hit_at_physical(x, y):
                    return True, HTCLIENT
                return True, HTTRANSPARENT
        return super().nativeEvent(event_type, message)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if self._protected:
            return
        hwnd = int(self.winId())
        win32.exclude_from_capture(hwnd)
        try:
            ex = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            _user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                   ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        except Exception:
            pass
        else:
            self._protected = True

    # ---------------- 拖动 ----------------
    def mousePressEvent(self, event):  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        hit = self._hit(event.position().toPoint())
        if not hit:
            return
        if hit == "close":
            self._armed_close = True
            self.update()
            return
        # 位移只认 QMouseEvent 的全局坐标：它就是系统报的光标位置，逐像素准
        # （真机实测拖 90 物理 px = 60 逻辑 px，框正好走 60，不多不少）。
        # 别换成 GetCursorPos()——离屏/合成事件的测试里光标根本不在那儿。
        self._press = event.globalPosition().toPoint()
        self._box0 = QRect(self._box)
        self._drag = "move" if hit == "chip" else hit
        self._active = True
        self.update()

    def mouseMoveEvent(self, event):  # noqa: N802
        pos = event.position().toPoint()
        if self._drag:
            g = event.globalPosition().toPoint()
            if self._press is None:
                return
            self._drag_to(g.x() - self._press.x(), g.y() - self._press.y())
            return
        # 中间是穿透区，收不到 move；能进来的都是边和标签
        self.setCursor(_CURSORS.get(self._hit(pos), Qt.ArrowCursor))
        if self._armed_close and not self._close_local().contains(pos):
            self._armed_close = False
            self.update()

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        if self._armed_close:
            self._armed_close = False
            if self._close_local().contains(event.position().toPoint()):
                self.close_requested.emit()
            self.update()
            return
        if not self._drag:
            return
        moved = self._box != self._box0
        self._drag = ""
        self._active = False
        self.unsetCursor()
        self.update()
        if moved:
            self.committed.emit(self.box_rect())

    def leaveEvent(self, event):  # noqa: N802
        self.unsetCursor()
        super().leaveEvent(event)

    def _drag_to(self, dx: int, dy: int) -> None:
        r = QRect(self._box0)
        d = self._drag
        if d == "move":
            r.translate(dx, dy)
        else:
            x0, x1 = r.left(), r.left() + r.width()
            y0, y1 = r.top(), r.top() + r.height()
            if "l" in d:
                x0 = min(x0 + dx, x1 - MIN_W)
            if "r" in d:
                x1 = max(x1 + dx, x0 + MIN_W)
            if "t" in d:
                y0 = min(y0 + dy, y1 - MIN_H)
            if "b" in d:
                y1 = max(y1 + dy, y0 + MIN_H)
            r = QRect(x0, y0, x1 - x0, y1 - y0)
        self._box = r
        self._apply_geometry()
        self.update()

    # ---------------- 绘制 ----------------
    def _band_rects(self, b: QRect) -> tuple[QRect, QRect, QRect, QRect]:
        """四条可拖边带。必须和 _hit 的判定完全重合，否则会出现"看着能拉、
        点下去却被吞掉"的 1px 死区。"""
        return (
            QRect(b.left(), b.top(), BAND, b.height()),
            QRect(b.right() - BAND + 1, b.top(), BAND, b.height()),
            QRect(b.left(), b.top(), b.width(), BAND),
            QRect(b.left(), b.bottom() - BAND + 1, b.width(), BAND),
        )

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        # 1px 虚线不关抗锯齿会糊成 2px 灰线
        p.setRenderHint(QPainter.Antialiasing, False)
        b = self._box_local().adjusted(0, 0, -1, -1)

        # ① 先给边带垫一层 alpha=1：肉眼无感，但这 8px 从此算窗口的一部分，
        #    才拖得动（alpha=0 的像素系统直接当不存在）
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, HIT_ALPHA))
        for r in self._band_rects(b):
            p.drawRect(r)

        # ② 深色底线打底，橙虚线压在上面：浅色内容和深色内容上都看得清
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(*SHADOW), 1))
        p.drawRect(b)
        pen = QPen(QColor(FRAME))
        pen.setWidth(1)
        if self._active:
            pen.setStyle(Qt.SolidLine)
        else:
            pen.setStyle(Qt.CustomDashLine)
            pen.setDashPattern([5, 4])
        p.setPen(pen)
        p.drawRect(b)

        # ③ 四角角标：告诉用户"这里是能拉的"，虚线本身只说明"这是个框"
        p.setPen(QPen(QColor(FRAME), 2))
        arm = 13
        for cx, cy, sx, sy in ((b.left(), b.top(), 1, 1),
                               (b.right(), b.top(), -1, 1),
                               (b.left(), b.bottom(), 1, -1),
                               (b.right(), b.bottom(), -1, -1)):
            p.drawLine(cx, cy, cx + sx * arm, cy)
            p.drawLine(cx, cy, cx, cy + sy * arm)

        self._paint_chip(p)
        p.end()

    def _paint_chip(self, p: QPainter) -> None:
        chip = self._chip_in_local()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(*PLATE))
        p.drawRoundedRect(chip, 5, 5)

        # 抓握点：两列三点，暗示可拖动
        p.setBrush(QColor(FRAME))
        gx = chip.left() + 6
        for i in range(3):
            for j in range(2):
                p.drawEllipse(QPoint(gx + j * 4, chip.top() + 6 + i * 4), 1, 1)

        p.setFont(self._font)
        p.setPen(QColor(230, 226, 218))
        tx = chip.left() + GRIP_W + 6
        tw = self._chip_text_w()
        p.drawText(QRect(tx, chip.top(), tw, chip.height()),
                   int(Qt.AlignLeft | Qt.AlignVCenter), self._chip_text())

        c = self._close_local()
        p.setPen(QColor(200, 196, 188) if not self._armed_close
                 else QColor(FRAME))
        p.drawText(c, int(Qt.AlignCenter), "×")
