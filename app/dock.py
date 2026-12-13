"""边缘吸附悬浮窗：拖到屏幕边自动停靠，贴边收缩成悬浮条，悬停/点击展开。

状态机：
  floating  --拖拽结束靠近某边-->  docked(collapsed)
  docked(collapsed)  --鼠标进入悬浮条 150ms-->  docked(expanded)
  docked(collapsed)  --点击悬浮条-->  docked(expanded)
  docked(expanded)  --鼠标离开面板延时-->  docked(collapsed)
  docked(expanded)  --pin-->  不自动收缩
  docked(expanded)  --拖拽结束远离所有边-->  floating

实现要点：
- 不改动面板内容，停靠/展开只改几何与显隐；收缩态用一条独立的悬浮条承载 hover/点击。
- 拖拽结束用 Move 事件静默定时器近似；程序化改几何时屏蔽，防止把自己的移动误判成用户拖拽。
- 拖到边缘时先显示吸附预览条，松手（静默期结束）才真正停靠。
- suspend/resume 只隐藏窗口、保留 edge/expanded/pinned，供全屏面板与截图流程往返。
"""
from __future__ import annotations

import time

from PySide6.QtCore import (
    QEasingCurve, QEvent, QObject, QPoint, QPropertyAnimation, QRect, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QEnterEvent, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .mini_state import COLLAPSED, DOCKED, EDGES, FLOAT
from .ui_kit import ACCENT, ACCENT_HI, INK

BAR_THICK = 12         # 悬浮条厚度（扩大命中区）
SNAP_DIST = 24         # 拖拽结束距边多近算吸附
HOVER_DELAY = 150      # 悬停多久展开
COLLAPSE_DELAY = 350   # 鼠标离开后多久收缩
MOVE_SETTLE = 160      # 拖拽结束判定静默期
PREVIEW_THICK = 3


def snap_preview_rect(edge: str, panel: QRect, screen: QRect,
                      thickness: int = PREVIEW_THICK) -> QRect:
    """吸附预览条：贴着目标边，长度跟随面板，夹在屏幕内。"""
    w = min(panel.width(), screen.width())
    h = min(panel.height(), screen.height())
    if edge == "left":
        y = max(screen.top(), min(panel.top(), screen.bottom() + 1 - h))
        return QRect(screen.left(), y, thickness, h)
    if edge == "right":
        y = max(screen.top(), min(panel.top(), screen.bottom() + 1 - h))
        return QRect(screen.right() + 1 - thickness, y, thickness, h)
    x = max(screen.left(), min(panel.left(), screen.right() + 1 - w))
    if edge == "top":
        return QRect(x, screen.top(), w, thickness)
    return QRect(x, screen.bottom() + 1 - thickness, w, thickness)


class DockBar(QWidget):
    """贴边悬浮条：箭头提示方位，支持 hover 与点击两种展开方式。"""

    hovered = Signal()
    left = Signal()
    clicked = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self._edge = "right"
        self._hover = False
        self._pinned = False
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("点击展开功能条")

    def set_edge(self, edge: str) -> None:
        self._edge = edge
        self.update()

    def set_pinned(self, pinned: bool) -> None:
        self._pinned = bool(pinned)
        self.update()

    def enterEvent(self, event):  # noqa: N802
        self._hover = True
        self.update()
        self.hovered.emit()
        if isinstance(event, QEnterEvent):
            super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hover = False
        self.update()
        self.left.emit()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            event.accept()
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(1, 1, -1, -1)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(ACCENT_HI if self._hover else ACCENT))
        p.drawRoundedRect(r, 5, 5)

        # 方位箭头：right 边向左指，提示「从这里抽出来」
        cx, cy = r.center().x(), r.center().y()
        pen = QPen(QColor(INK), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        if self._edge == "left":
            p.drawPolyline([QPoint(cx - 2, cy - 3), QPoint(cx + 1, cy), QPoint(cx - 2, cy + 3)])
        elif self._edge == "right":
            p.drawPolyline([QPoint(cx + 2, cy - 3), QPoint(cx - 1, cy), QPoint(cx + 2, cy + 3)])
        elif self._edge == "top":
            p.drawPolyline([QPoint(cx - 3, cy - 2), QPoint(cx, cy + 1), QPoint(cx + 3, cy - 2)])
        else:
            p.drawPolyline([QPoint(cx - 3, cy + 2), QPoint(cx, cy - 1), QPoint(cx + 3, cy + 2)])

        if self._pinned:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(INK))
            p.drawEllipse(QPoint(cx, r.top() + 3), 1, 1)
        else:
            # 品牌点：给细条一个可辨认的锚点，不与方位箭头抢视线
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ACCENT_HI))
            bx = r.left() + 3 if self._edge in ("top", "bottom") else cx
            by = r.top() + 3 if self._edge in ("left", "right") else r.bottom() - 3
            p.drawEllipse(QPoint(bx, by), 1, 1)
        p.end()


class SnapPreview(QWidget):
    """拖拽到边缘时的半透明落点提示，不接收鼠标。"""

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool | Qt.WindowDoesNotAcceptFocus
                            | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def show_for(self, edge: str, panel: QRect, screen: QRect) -> None:
        self.setGeometry(snap_preview_rect(edge, panel, screen))
        self.show()
        self.raise_()

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        color = QColor(ACCENT)
        color.setAlpha(180)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 2, 2)
        p.end()


class EdgeDock(QObject):
    changed = Signal()

    def __init__(self, panel: QWidget, screen_provider=None):
        super().__init__(panel)
        self.panel = panel
        self.edge: str | None = None     # left/right/top/bottom，None=自由浮动
        self.expanded = False
        self.pinned = False
        self._animating = False
        self._suspended = False
        self._screen_provider = screen_provider
        self._suppress_moves_until = 0.0
        self._anim: QPropertyAnimation | None = None

        self.bar = DockBar()
        self.bar.hovered.connect(self._bar_hovered)
        self.bar.left.connect(self._bar_left)
        self.bar.clicked.connect(self._bar_clicked)
        self.preview = SnapPreview()

        self._hover_t = QTimer(self)
        self._hover_t.setSingleShot(True)
        self._hover_t.setInterval(HOVER_DELAY)
        self._hover_t.timeout.connect(self._hover_timeout)

        self._collapse_t = QTimer(self)
        self._collapse_t.setSingleShot(True)
        self._collapse_t.setInterval(COLLAPSE_DELAY)
        self._collapse_t.timeout.connect(self._collapse)

        self._move_t = QTimer(self)
        self._move_t.setSingleShot(True)
        self._move_t.setInterval(MOVE_SETTLE)
        self._move_t.timeout.connect(self._move_settled)

        panel.installEventFilter(self)

    # ---------------- 状态 ----------------
    def state(self) -> str:
        if self.edge is None:
            return FLOAT
        return DOCKED if self.expanded else COLLAPSED

    def set_state(self, edge: str | None, collapsed: bool, pinned: bool = False) -> None:
        """恢复持久化形态；只摆状态，不主动显隐，随后由 resume() 呈现。"""
        self._stop_timers()
        self.preview.hide()
        self.bar.hide()
        if edge not in EDGES:
            self.edge = None
            self.expanded = False
            self.pinned = False
        else:
            self.edge = edge
            self.expanded = not collapsed
            self.pinned = bool(pinned) if self.expanded else False
        self.bar.set_edge(self.edge or "right")
        self.bar.set_pinned(self.pinned)
        if not self._suspended:
            self.panel.hide()

    # ---------------- 事件 ----------------
    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.panel:
            t = event.type()
            if t == QEvent.Move:
                if (not self._animating and not self._suspended
                        and time.monotonic() >= self._suppress_moves_until):
                    self._move_t.start()
                    self._update_preview()
            elif t == QEvent.Enter:
                self._collapse_t.stop()
            elif t == QEvent.Leave:
                if self.edge and self.expanded and not self.pinned:
                    self._collapse_t.start()
        return super().eventFilter(obj, event)

    # ---------------- 屏幕/几何 ----------------
    def _panel_rect(self) -> QRect:
        return QRect(self.panel.pos(), self.panel.size())

    def _screen_rect(self) -> QRect:
        if self._screen_provider is not None:
            return self._screen_provider()
        scr = QGuiApplication.screenAt(self.panel.geometry().center())
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _edge_dist(self, g: QRect, s: QRect) -> dict[str, int]:
        return {
            "left": g.left() - s.left(),
            "right": s.right() - g.right(),
            "top": g.top() - s.top(),
            "bottom": s.bottom() - g.bottom(),
        }

    def _nearest_edge(self, g: QRect, s: QRect):
        d = self._edge_dist(g, s)
        e = min(d, key=d.get)
        return e if d[e] <= SNAP_DIST else None

    def _align_expanded(self) -> QPoint:
        s = self._screen_rect()
        g = self._panel_rect()
        w, h = g.width(), g.height()
        if self.edge == "left":
            return QPoint(s.left(), max(s.top(), min(g.top(), s.bottom() + 1 - h)))
        if self.edge == "right":
            return QPoint(s.right() + 1 - w, max(s.top(), min(g.top(), s.bottom() + 1 - h)))
        if self.edge == "top":
            return QPoint(max(s.left(), min(g.left(), s.right() + 1 - w)), s.top())
        return QPoint(max(s.left(), min(g.left(), s.right() + 1 - w)), s.bottom() + 1 - h)

    def _place_bar(self) -> None:
        s = self._screen_rect()
        g = self._panel_rect()
        if self.edge in ("left", "right"):
            x = s.left() if self.edge == "left" else s.right() + 1 - BAR_THICK
            h = min(g.height(), s.height())
            y = max(s.top(), min(g.top(), s.bottom() + 1 - h))
            self.bar.setGeometry(x, y, BAR_THICK, h)
        else:
            y = s.top() if self.edge == "top" else s.bottom() + 1 - BAR_THICK
            w = min(g.width(), s.width())
            x = max(s.left(), min(g.left(), s.right() + 1 - w))
            self.bar.setGeometry(x, y, w, BAR_THICK)
        self.bar.set_edge(self.edge or "right")

    def _move_panel(self, pos: QPoint) -> None:
        self._suppress_moves_until = time.monotonic() + 0.25
        self.panel.move(pos)

    def _update_preview(self) -> None:
        if self._animating or self._suspended or not self.panel.isVisible():
            self.preview.hide()
            return
        g = self._panel_rect()
        near = self._nearest_edge(g, self._screen_rect())
        if near:
            self.preview.show_for(near, g, self._screen_rect())
        else:
            self.preview.hide()

    # ---------------- 拖拽结束 ----------------
    def _move_settled(self) -> None:
        self.preview.hide()
        if self._animating or self._suspended or not self.panel.isVisible():
            return
        g = self._panel_rect()
        s = self._screen_rect()
        near = self._nearest_edge(g, s)
        if self.edge is None:
            if near:
                self.dock(near)
            else:
                self.changed.emit()          # 自由位置也要落盘
            return
        if near is None:
            self.undock()
        elif near != self.edge:
            self.dock(near)
        else:
            self._move_panel(self._align_expanded())
            if self.pinned:
                self.expanded = True
                self.bar.hide()
                self.panel.show()
                self.panel.raise_()
                self.changed.emit()
            elif self.expanded:
                self._collapse_t.start()
            else:
                self._collapse()

    # ---------------- 对外动作 ----------------
    def toggle(self) -> None:
        if self.edge is None:
            s = self._screen_rect()
            g = self._panel_rect()
            d = self._edge_dist(g, s)
            self.dock(min(d, key=d.get))
        else:
            self.undock()

    def dock(self, edge: str) -> None:
        if edge not in EDGES:
            return
        self.edge = edge
        self.expanded = False
        self.pinned = False
        self.bar.set_pinned(False)
        self._collapse()

    def undock(self) -> None:
        if self.edge is None:
            return
        self.edge = None
        self.expanded = False
        self.pinned = False
        self._stop_timers()
        self.bar.hide()
        self.preview.hide()
        if not self._suspended:
            self.panel.show()
            self.panel.raise_()
        self.changed.emit()

    def expand(self) -> None:
        if self._suspended or self.edge is None or self.expanded:
            return
        self.expanded = True
        self._stop_timers()
        self.bar.hide()
        self.preview.hide()
        target = self._align_expanded()
        self._animating = True
        self.panel.show()
        self.panel.raise_()
        self._screen_rect()
        w, h = self.panel.width(), self.panel.height()
        if self.edge == "left":
            start = QPoint(target.x() - w, target.y())
        elif self.edge == "right":
            start = QPoint(target.x() + w, target.y())
        elif self.edge == "top":
            start = QPoint(target.x(), target.y() - h)
        else:
            start = QPoint(target.x(), target.y() + h)
        self._move_panel(start)
        anim = QPropertyAnimation(self.panel, b"pos", self)
        anim.setDuration(140)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.finished.connect(self._anim_done)
        anim.finished.connect(anim.deleteLater)   # 每次展开都新建，别攒在 QObject 子树里
        anim.start()
        self._anim = anim

    def _collapse(self) -> None:
        if self.edge is None or self._suspended:
            return
        if self._anim is not None:
            self._anim.stop()
            self._anim.deleteLater()
            self._anim = None
        self._animating = False
        self.expanded = False
        self._stop_timers()
        self.panel.hide()
        self._place_bar()
        self.bar.show()
        self.bar.raise_()
        self.changed.emit()

    def set_pinned(self, pinned: bool) -> None:
        new = bool(pinned) if self.edge is not None else False
        if new == self.pinned:
            return
        self.pinned = new
        self.bar.set_pinned(new)
        if new:
            self._collapse_t.stop()
        elif self.edge and self.expanded and not self.panel.underMouse():
            self._collapse_t.start()
        self.changed.emit()

    def reposition_expanded(self) -> None:
        """pin 钮显隐改变宽度后，贴边展开的面板重新对齐。"""
        if self.edge and self.expanded and not self._suspended:
            self._move_panel(self._align_expanded())

    # ---------------- 悬停/点击 ----------------
    def _bar_hovered(self) -> None:
        if self.edge and not self.expanded and not self._suspended:
            self._hover_t.start()

    def _bar_left(self) -> None:
        self._hover_t.stop()

    def _bar_clicked(self) -> None:
        self._hover_t.stop()
        if self.edge and not self.expanded and not self._suspended:
            self.expand()

    def _hover_timeout(self) -> None:
        if self.edge and not self.expanded and not self._suspended:
            self.expand()

    # ---------------- 生命周期 ----------------
    def suspend(self) -> None:
        """隐藏面板/条/预览但保留形态；全屏主窗和截图流程用。"""
        self._suspended = True
        self._stop_timers()
        if self._anim is not None:
            self._anim.stop()
            self._anim.deleteLater()
            self._anim = None
        self._animating = False
        self.preview.hide()
        self.bar.hide()
        self.panel.hide()

    def resume(self, show_panel: bool = True) -> None:
        self._suspended = False
        self._stop_timers()
        self.preview.hide()
        self._suppress_moves_until = time.monotonic() + 0.25
        if not show_panel:
            self.panel.hide()
            self.bar.hide()
            return
        if self.edge is None:
            self.bar.hide()
            self.panel.show()
            self.panel.raise_()
        elif self.expanded:
            self.bar.hide()
            self.panel.show()
            self._move_panel(self._align_expanded())
            self.panel.raise_()
        else:
            self.panel.hide()
            self._place_bar()
            self.bar.show()
            self.bar.raise_()

    def _anim_done(self) -> None:
        self._animating = False
        self._anim = None
        self.changed.emit()

    def _stop_timers(self) -> None:
        self._hover_t.stop()
        self._collapse_t.stop()
        self._move_t.stop()

    def shutdown(self) -> None:
        self._stop_timers()
        if self._anim is not None:
            self._anim.stop()
            self._anim.deleteLater()
            self._anim = None
        self._animating = False
        self.preview.hide()
        self.bar.hide()
        self.preview.close()
        self.bar.close()
