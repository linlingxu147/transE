"""边缘吸附悬浮窗：拖到屏幕边自动停靠，贴边收缩成悬浮条，悬停展开。

状态机：
  floating  --拖拽结束靠近某边-->  docked(collapsed)
  docked(collapsed)  --鼠标进入悬浮条-->  docked(expanded)
  docked(expanded)  --鼠标离开面板延时-->  docked(collapsed)
  docked(expanded)  --拖拽结束远离所有边-->  floating

实现要点：
- 不改动面板内容，停靠/展开只改几何与显隐；收缩态用一条独立的细悬浮条承载 hover。
- 拖拽结束用 Move 事件静默定时器近似（避免子类化 nativeEvent），程序化改几何时置
  _animating 屏蔽，防止把自己的移动误判成用户拖拽。
- 展开/收缩后面板置顶但不抢焦点（WA_ShowWithoutActivating），不打断当前操作。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer, QPropertyAnimation, QEasingCurve
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

BAR_THICK = 8          # 悬浮条厚度
SNAP_DIST = 24         # 拖拽结束距边多近算吸附
COLLAPSE_DELAY = 350   # 鼠标离开后多久收缩
MOVE_SETTLE = 160      # 拖拽结束判定静默期
ACCENT = "#8ab4f8"


class DockBar(QWidget):
    """贴边细悬浮条，只负责承载 hover 触发展开。"""

    def __init__(self, on_hover):
        super().__init__(None)
        self._on_hover = on_hover
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setStyleSheet(f"background:{ACCENT};")
        self.setCursor(Qt.PointingHandCursor)

    def enterEvent(self, event):  # noqa: N802
        self._on_hover()
        super().enterEvent(event)


class EdgeDock(QObject):
    def __init__(self, panel: QWidget):
        super().__init__(panel)
        self.panel = panel
        self.edge: str | None = None     # left/right/top/bottom，None=自由浮动
        self.expanded = False
        self._animating = False
        self.bar = DockBar(self._bar_hover)

        self._collapse_t = QTimer(self)
        self._collapse_t.setSingleShot(True)
        self._collapse_t.setInterval(COLLAPSE_DELAY)
        self._collapse_t.timeout.connect(self._collapse)

        self._move_t = QTimer(self)
        self._move_t.setSingleShot(True)
        self._move_t.setInterval(MOVE_SETTLE)
        self._move_t.timeout.connect(self._move_settled)

        panel.installEventFilter(self)

    # ---------------- 事件 ----------------
    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.panel:
            t = event.type()
            if t == QEvent.Move:
                if not self._animating:
                    self._move_t.start()
            elif t == QEvent.Enter:
                self._collapse_t.stop()
            elif t == QEvent.Leave:
                if self.edge and self.expanded:
                    self._collapse_t.start()
        return super().eventFilter(obj, event)

    # ---------------- 屏幕/几何 ----------------
    def _screen_rect(self) -> QRect:
        scr = QGuiApplication.screenAt(self.panel.frameGeometry().center())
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

    # ---------------- 拖拽结束 ----------------
    def _move_settled(self):
        if self._animating or not self.panel.isVisible():
            return
        g = self.panel.frameGeometry()
        s = self._screen_rect()
        near = self._nearest_edge(g, s)
        if self.edge is None:
            if near:
                self.dock(near)
        else:
            if near is None:
                self.undock()
            elif near != self.edge:
                self.dock(near)
            else:
                # 仍贴同边：重新对齐并回到收缩待命
                self._align_expanded()
                self._collapse_t.start()

    # ---------------- 对外动作 ----------------
    def toggle(self):
        if self.edge is None:
            s = self._screen_rect()
            g = self.panel.frameGeometry()
            d = self._edge_dist(g, s)
            self.dock(min(d, key=d.get))
        else:
            self.undock()

    def dock(self, edge: str):
        self.edge = edge
        self._collapse()

    def undock(self):
        self.edge = None
        self.expanded = False
        self._collapse_t.stop()
        self.bar.hide()
        self.panel.show()

    # ---------------- 收缩 / 展开 ----------------
    def _collapse(self):
        if self.edge is None:
            return
        self.expanded = False
        self._collapse_t.stop()
        self.panel.hide()
        s = self._screen_rect()
        g = self.panel.frameGeometry()
        if self.edge in ("left", "right"):
            x = s.left() if self.edge == "left" else s.right() - BAR_THICK + 1
            y = max(s.top(), min(g.top(), s.bottom() - g.height()))
            self.bar.setGeometry(x, y, BAR_THICK, g.height())
        else:
            y = s.top() if self.edge == "top" else s.bottom() - BAR_THICK + 1
            x = max(s.left(), min(g.left(), s.right() - g.width()))
            self.bar.setGeometry(x, y, g.width(), BAR_THICK)
        self.bar.show()
        self.bar.raise_()

    def _bar_hover(self):
        if self.edge and not self.expanded:
            self._expand()

    def _align_expanded(self):
        s = self._screen_rect()
        g = self.panel.frameGeometry()
        w, h = g.width(), g.height()
        if self.edge == "left":
            pos = QPoint(s.left(), max(s.top(), min(g.top(), s.bottom() - h)))
        elif self.edge == "right":
            pos = QPoint(s.right() - w + 1, max(s.top(), min(g.top(), s.bottom() - h)))
        elif self.edge == "top":
            pos = QPoint(max(s.left(), min(g.left(), s.right() - w)), s.top())
        else:
            pos = QPoint(max(s.left(), min(g.left(), s.right() - w)), s.bottom() - h + 1)
        return pos

    def _expand(self):
        self.expanded = True
        self._collapse_t.stop()
        self.bar.hide()
        target = self._align_expanded()
        self._animating = True
        self.panel.show()
        self.panel.raise_()
        # 从边外滑入，模拟侧边栏抽出
        s = self._screen_rect()
        w, h = self.panel.width(), self.panel.height()
        if self.edge == "left":
            start = QPoint(target.x() - w, target.y())
        elif self.edge == "right":
            start = QPoint(target.x() + w, target.y())
        elif self.edge == "top":
            start = QPoint(target.x(), target.y() - h)
        else:
            start = QPoint(target.x(), target.y() + h)
        self.panel.move(start)
        anim = QPropertyAnimation(self.panel, b"pos", self)
        anim.setDuration(140)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.finished.connect(self._anim_done)
        anim.start()
        self._anim = anim

    def _anim_done(self):
        self._animating = False