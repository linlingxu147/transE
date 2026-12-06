"""截图翻译的框选层：全屏压暗 + 拖拽亮区 + 尺寸标注。

进入时抓一次整块虚拟桌面做底图：选区里画的是这张底图的"原样"裁切，
所以压暗不影响取词——确认后直接用选区物理坐标二次抓屏，底图只用于观感。
坐标换算：窗口几何走逻辑像素，抓屏/OCR 走物理像素，按主屏 dpr 换算
（混合 dpr 多屏为近似，单屏/同 dpr 多屏精确）。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from . import win32
from .ui_kit import ACCENT, CANVAS, FONT_MONO, INK

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79


class SnipOverlay(QWidget):
    accepted = Signal(QRect)   # 物理像素矩形
    cancelled = Signal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self._start: QPoint | None = None
        self._sel: QRect | None = None

        u = win32.user32
        vx, vy = u.GetSystemMetrics(SM_XVIRTUALSCREEN), u.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw, vh = u.GetSystemMetrics(SM_CXVIRTUALSCREEN), u.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        from PySide6.QtGui import QGuiApplication
        self._dpr = QGuiApplication.primaryScreen().devicePixelRatio()
        cap = win32.ScreenCapturer(vw, vh)
        arr = cap.grab(vx, vy)
        cap.close()
        img = QImage(arr.tobytes(), vw, vh, QImage.Format_ARGB32)
        self._pm = QPixmap.fromImage(img.copy())
        self.setGeometry(QRect(int(vx / self._dpr), int(vy / self._dpr),
                               int(vw / self._dpr), int(vh / self._dpr)))

    # ------------------------------------------------------------------
    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.drawPixmap(self.rect(), self._pm)
        p.fillRect(self.rect(), QColor(6, 8, 12, 120))
        hint = "拖拽框选要翻译的区域 · Esc 取消"
        p.setPen(QColor(INK))
        f = p.font()
        f.setPixelSize(13)
        p.setFont(f)
        tw = p.fontMetrics().horizontalAdvance(hint)
        hr = QRect((self.width() - tw) // 2 - 12, 18, tw + 24, 28)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(CANVAS))
        p.drawRoundedRect(hr, 14, 14)
        p.setPen(QColor(INK))
        p.drawText(hr, Qt.AlignCenter, hint)
        if self._sel is not None and not self._sel.isNull():
            s = self._sel
            src = QRect(int(s.x() * self._dpr), int(s.y() * self._dpr),
                        max(1, int(s.width() * self._dpr)),
                        max(1, int(s.height() * self._dpr)))
            p.drawPixmap(s, self._pm, src)
            p.setBrush(Qt.NoBrush)
            p.setPen(QColor(ACCENT))
            p.drawRect(s.adjusted(0, 0, -1, -1))
            label = f"{src.width()}×{src.height()}"
            p.setFont(_mono_font())
            lw = p.fontMetrics().horizontalAdvance(label) + 12
            lr = QRect(s.left(), s.top() - 24 if s.top() >= 24 else s.bottom() + 4, lw, 20)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(CANVAS))
            p.drawRoundedRect(lr, 4, 4)
            p.setPen(QColor(INK))
            p.drawText(lr, Qt.AlignCenter, label)
        p.end()

    # ------------------------------------------------------------------
    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._start = event.position().toPoint()
            self._sel = QRect(self._start, self._start)
            self.update()
        elif event.button() == Qt.RightButton:
            self._finish(False)

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._start is not None:
            self._sel = QRect(self._start, event.position().toPoint()).normalized()
            self.update()

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() != Qt.LeftButton or self._sel is None:
            return
        ok = self._sel.width() >= 8 and self._sel.height() >= 8
        self._finish(ok)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self._finish(False)
        else:
            super().keyPressEvent(event)

    def _finish(self, ok: bool) -> None:
        sel = self._sel
        self._start = None
        self.hide()
        if ok and sel is not None:
            d = self._dpr
            self.accepted.emit(QRect(int(sel.x() * d), int(sel.y() * d),
                                     int(sel.width() * d), int(sel.height() * d)))
        else:
            self.cancelled.emit()
        self.deleteLater()


def _mono_font():
    from PySide6.QtGui import QFont
    f = QFont(FONT_MONO)
    f.setPixelSize(11)
    return f