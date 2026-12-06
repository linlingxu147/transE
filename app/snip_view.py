"""截图翻译的成图：把译文按实时覆盖层的同一套排版画回截图，并提供查看窗口。

排版完全复用 overlay.paint_items：两遍绘制（先铺全部底衬、再画全部文字）、
底衬外扩按行高比例、字号继承原文字号（src_px）。
所以成图和实时覆盖长得一样，只是它是一张静态图，可以放大、另存、贴给别人。
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel, QPushButton,
    QVBoxLayout, QWidget,
)

from .overlay import OverlayItem, bgra_to_qimage, paint_items
from .store import src_px_of
from .ui_kit import CANVAS, INK, INK_DIM, LINE, LINE_SOFT, WORLD
from .vision import edge_patch, sample_bg_color, text_color


def build_items(img_bgra: np.ndarray, blocks: list, targets: list[str]) -> list[OverlayItem]:
    """把 OCR 行块 + 译文组装成覆盖层条目（坐标为截图的物理像素）。"""
    items: list[OverlayItem] = []
    for i, (b, tgt) in enumerate(zip(blocks, targets)):
        tgt = (tgt or "").strip()
        if not tgt or tgt == (b.text or "").strip():
            continue        # 空译文、或同语种原样回填：不必重画，保留原样更干净
        rect = b.rect
        items.append(OverlayItem(
            rid=i + 1,
            rect=(int(rect[0]), int(rect[1]), max(2, int(rect[2])), max(2, int(rect[3]))),
            text=tgt,
            fg=text_color(img_bgra, rect),
            bg=sample_bg_color(img_bgra, rect),
            rev=0,
            patch=bgra_to_qimage(edge_patch(img_bgra, rect)),
            src_px=src_px_of(b),
        ))
    return items


def render(img_bgra: np.ndarray, items: list[OverlayItem]) -> QImage:
    """在截图上铺译文，返回成图（ARGB32，物理像素）。"""
    canvas = bgra_to_qimage(img_bgra).copy()
    p = QPainter(canvas)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    paint_items(p, items, QRectF(canvas.rect()), 255, {})
    p.end()
    return canvas


class _ImageView(QWidget):
    """自适应缩放 + 滚轮缩放 + 拖拽平移；空白为深底棋盘。"""

    MIN_Z, MAX_Z = 0.2, 8.0

    activated = Signal()          # 双击：内嵌预览用来打开大图，大图窗用来复位

    def __init__(self):
        super().__init__()
        self._img: QImage | None = None
        self._fit = 1.0
        self._cap = 2.0           # fit 上限：内嵌预览可放大填满，大图窗不再外插
        self._zoom = 1.0          # 相对 fit 的倍数
        self._pan = QPointF(0, 0)
        self._drag: QPointF | None = None
        self.setMinimumSize(480, 180)
        self.setCursor(Qt.OpenHandCursor)
        self.setMouseTracking(True)

    def set_fit_cap(self, cap: float) -> None:
        self._cap = cap
        self._refit()
        self.update()

    def _refit(self) -> None:
        if self._img is not None and not self._img.isNull():
            self._fit = min(self._cap,
                            self.width() / max(1, self._img.width()),
                            self.height() / max(1, self._img.height()))

    def set_image(self, img: QImage) -> None:
        self._img = img
        self._zoom = 1.0
        self._pan = QPointF(0, 0)
        self._refit()
        self.update()

    def _scale(self) -> float:
        if self._img is None or self._img.isNull():
            return 1.0
        return self._fit * self._zoom

    def _target(self) -> QRectF:
        if self._img is None:
            return QRectF()
        s = self._scale()
        w, h = self._img.width() * s, self._img.height() * s
        y = (self.height() - h) / 2 + self._pan.y()
        if h <= self.height() - 24:
            y = 10 + self._pan.y()      # 整张都看得到时贴顶，别悬在中间空一大片
        return QRectF((self.width() - w) / 2 + self._pan.x(), y, w, h)

    def resizeEvent(self, event):  # noqa: N802
        self._refit()
        super().resizeEvent(event)

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(CANVAS))
        if self._img is None or self._img.isNull():
            p.setPen(QColor(INK_DIM))
            p.drawText(self.rect(), Qt.AlignCenter, "还没有译文图")
            p.end()
            return
        tgt = self._target()
        # 棋盘只铺在图片底下（用来露透明边），留白区保持平底色，不喧哗
        p.save()
        p.setClipRect(tgt)
        step = 12
        x0, y0 = tgt.left(), tgt.top()
        for yy in range(0, int(tgt.height()) + step, step):
            for xx in range(0, int(tgt.width()) + step, step):
                if ((xx // step) + (yy // step)) % 2 == 0:
                    p.fillRect(QRectF(x0 + xx, y0 + yy, step, step), QColor(WORLD))
        p.restore()
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(tgt, self._img)
        p.setPen(QColor(LINE))
        p.setBrush(Qt.NoBrush)
        p.drawRect(tgt.adjusted(-0.5, -0.5, 0.5, 0.5))
        p.end()

    def wheelEvent(self, event):  # noqa: N802
        if self._img is None:
            return
        # 以光标为锚点缩放
        before = self._target()
        old = self._scale()
        k = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self._zoom = max(self.MIN_Z, min(self.MAX_Z, self._zoom * k))
        new = self._scale()
        if old > 0:
            pos = event.position()
            rel = QPointF((pos.x() - before.x()) / max(1e-6, before.width()),
                          (pos.y() - before.y()) / max(1e-6, before.height()))
            after = self._target()
            dx = pos.x() - (after.x() + rel.x() * after.width())
            dy = pos.y() - (after.y() + rel.y() * after.height())
            self._pan += QPointF(dx, dy)
        self.update()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag = event.position()
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._drag is not None:
            d = event.position() - self._drag
            self._pan += d
            self._drag = event.position()
            self.update()

    def mouseReleaseEvent(self, event):  # noqa: N802
        self._drag = None
        self.setCursor(Qt.OpenHandCursor)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        self.activated.emit()


class SnipPreview(QWidget):
    """内嵌在文本页里的译文成图预览：不另开窗口。

    头部一行：尺寸 + 看原文对比 / 复制 / 另存；
    图片区支持滚轮缩放、拖拽平移，双击发 activated（页面用来开大图）。
    回到文本框由页面顶部那个「译文图 / 译文文本」链接负责，这里不再重复。
    """

    activated = Signal()

    def __init__(self, hint_text: str = "双击打开大图 · 滚轮缩放 · 拖拽平移", parent=None):
        super().__init__(parent)
        self._trans: QImage | None = None
        self._orig: QImage | None = None

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(6)
        self._size = QLabel("")
        self._size.setObjectName("mono")
        self._cmp = QPushButton("看原文")
        self._cmp.setObjectName("small")
        self._cmp.setCheckable(True)
        self._cmp.toggled.connect(self._toggle_compare)
        copy = QPushButton("复制")
        copy.setObjectName("small")
        copy.setToolTip("把译文图放进剪贴板")
        copy.clicked.connect(self._copy)
        save = QPushButton("另存")
        save.setObjectName("small")
        save.setToolTip("另存为 PNG / JPG")
        save.clicked.connect(self._save)
        head.addWidget(self._size)
        head.addStretch(1)
        head.addWidget(self._cmp)
        head.addWidget(copy)
        head.addWidget(save)
        v.addLayout(head)

        self._view = _ImageView()
        self._view.setMinimumSize(240, 150)
        self._view.activated.connect(self.activated)
        v.addWidget(self._view, 1)

        hint = QLabel(hint_text)
        hint.setObjectName("faint")
        v.addWidget(hint)

    def set_images(self, trans: QImage, orig: QImage, dpr: float = 1.0) -> None:
        self._trans, self._orig = trans, orig
        self._size.setText(f"{trans.width()}×{trans.height()}px")
        if self._cmp.isChecked():
            self._cmp.setChecked(False)      # 触发 toggled，回到"看译文"
        self._view.set_image(trans)

    def clear(self) -> None:
        self._trans = self._orig = None
        self._size.setText("")
        self._cmp.setChecked(False)
        self._view.set_image(QImage())

    def _toggle_compare(self, on: bool) -> None:
        if self._trans is None or self._orig is None:
            return
        self._cmp.setText("看译文" if on else "看原文")
        self._view.set_image(self._orig if on else self._trans)

    def _copy(self) -> None:
        if self._trans is not None:
            QApplication.clipboard().setImage(self._trans)
            self._size.setText("已复制")

    def _save(self) -> None:
        if self._trans is None:
            return
        name = datetime.now().strftime("translated_%Y%m%d_%H%M%S.png")
        path, _ = QFileDialog.getSaveFileName(
            self, "保存译文图", name, "PNG 图片 (*.png);;JPEG 图片 (*.jpg)")
        if not path:
            return
        self._trans.save(path)
        self._size.setText(f"已保存 · {path}")


class SnipViewer(QDialog):
    """双击预览图打开的大图窗：按屏幕 1:1 显示，滚轮放大、拖拽、Esc 关。

    只做「看清楚」这一件事：开窗尺寸按图片的逻辑尺寸算（物理像素 / dpr），
    所以在高 DPI 屏上每个图像像素正好落一个屏幕像素，不糊也不小。
    """

    def __init__(self, trans: QImage, orig: QImage, dpr: float = 1.0, parent=None):
        super().__init__(parent)
        self.setObjectName("page")
        self.setWindowTitle(f"译文图 · {trans.width()}×{trans.height()}px")
        self._preview = SnipPreview(
            hint_text="滚轮缩放 · 拖拽平移 · 双击复位 · Esc 关闭")
        self._preview._view.set_fit_cap(1.0)      # 不把图插值放大，宁可按 1:1
        self._preview._view.activated.connect(self._reset)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.addWidget(self._preview)
        self._fit_window(trans, dpr)
        self._preview.set_images(trans, orig, dpr)

    def _fit_window(self, trans: QImage, dpr: float) -> None:
        lw = max(1.0, trans.width() / max(0.5, dpr))
        lh = max(1.0, trans.height() / max(0.5, dpr))
        scr = self.screen().availableGeometry() if self.screen() else None
        max_w = int(scr.width() * 0.92) if scr else 1400
        max_h = int(scr.height() * 0.88) if scr else 900
        self.resize(int(min(max_w, max(480, lw + 60))),
                    int(min(max_h, max(240, lh + 100))))
        if scr:
            self.move(scr.center().x() - self.width() // 2,
                      scr.center().y() - self.height() // 2)

    def set_images(self, trans: QImage, orig: QImage, dpr: float = 1.0) -> None:
        self.setWindowTitle(f"译文图 · {trans.width()}×{trans.height()}px")
        self._fit_window(trans, dpr)
        self._preview.set_images(trans, orig, dpr)

    def _reset(self) -> None:
        v = self._preview._view
        v._zoom = 1.0
        v._pan = QPointF(0, 0)
        v.update()