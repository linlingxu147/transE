"""Lens —— 框选理解：翻译 / 原位翻译 / 提取表格。

像素通道的双车道分工（实测见 lab/RESEARCH.md §3）：
  * 快车道 Windows.Media.Ocr：20 ms 级，翻译默认走这里；
  * 密车道 RapidOCR（app/ocr.py 共享引擎）：约 1 s，但小号粗体表头不漏，
    表格提取必须走这里，翻译快车道空结果时也用它兜底。

原位翻译把译文直接画回选区底图：底衬/字色/贴片与覆盖层同一套渲染，
产出可复制、可另存的译文图。
表格重建是纯几何算法（行聚类 + 左缘列聚类），零模型、零幻觉；
结果同时产出 Markdown 预览与 TSV / CSV 剪贴板文本，粘贴进 Excel 即为网格。
"""
from __future__ import annotations

import csv
import ctypes
import html
import io
import os
import threading
import time
from ctypes import wintypes

import numpy as np

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QGuiApplication, QImage, QPainter, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFileDialog, QHBoxLayout, QLabel,
    QPlainTextEdit, QPushButton, QStackedWidget, QTextBrowser, QVBoxLayout,
    QWidget,
)

from . import win32
from .log import get_logger
from .ocr import shared_engine
from .overlay import OverlayItem, bgra_to_qimage, paint_items
from .store import src_px_of
from .translate import translate_with_stats
from .ui_kit import (
    ACCENT, ACCENT_HI, ACCENT_HOVER, ACCENT_TEXT, FONT_MONO, FONT_UI, INK,
    INK_DIM, INK_FAINT, R3, R4, SLIP, SLIP_2, SLIP_LINE,
)
from .vision import (
    TextBlock, edge_patch, group_lines, looks_like_code, merge_paragraphs,
    sample_bg_color, should_translate, text_color,
)
from .win_ocr import OcrLine, WindowsOcr

MODES = (("translate", "翻译"), ("inplace", "原位翻译"), ("table", "提取表格"))


# ---------------------------------------------------------------- selection
def qimage_bgra(img: QImage) -> np.ndarray:
    """QImage → HxWx4 BGRA 连续数组，与抓屏链路同格式，供两条 OCR 车道。"""
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    h, w = img.height(), img.width()
    arr = np.frombuffer(img.constBits(), np.uint8).reshape(
        h, img.bytesPerLine() // 4, 4)
    return arr[:, :w, :].copy()


class LensOverlay(QWidget):
    """冻结桌面的框选层。默认为 Lens 单次框选；实时页选区域时改提示与最小边长，
    选完只读 physical 矩形，不触发任何 OCR。"""

    accepted = Signal(QRect, QRect)   # physical, logical
    cancelled = Signal()

    DEFAULT_HINT = "拖拽框选 · 翻译 / 原位翻译 / 提取表格 · Esc 取消"

    def __init__(self, hint: str | None = None, min_side: int = 12) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                            Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self._start: QPoint | None = None
        self._sel: QRect | None = None
        self._hint = hint or self.DEFAULT_HINT
        # 单次框选 12px 就够（OCR 自己会判空）；实时区域太小没有意义，
        # 调用方可以抬到 24px，免得选出一条看不见的缝。
        self._min_side = max(4, int(min_side))

        u = win32.user32
        self._vx = u.GetSystemMetrics(76)
        self._vy = u.GetSystemMetrics(77)
        vw = u.GetSystemMetrics(78)
        vh = u.GetSystemMetrics(79)
        scr = QGuiApplication.primaryScreen()
        self._dpr = scr.devicePixelRatio() if scr is not None else 1.0
        cap = win32.ScreenCapturer(vw, vh)
        try:
            arr = cap.grab(self._vx, self._vy)
        finally:
            cap.close()
        img = QImage(arr.data, vw, vh, arr.strides[0],
                     QImage.Format.Format_ARGB32).copy()
        self._pm = QPixmap.fromImage(img)
        # 覆盖整个虚拟桌面：只铺主屏的话副屏上根本框选不到
        self.setGeometry(scr.virtualGeometry() if scr is not None
                         else QRect(0, 0, int(vw / self._dpr), int(vh / self._dpr)))

    def _dpr_at(self, pt: QPoint) -> float:
        """选区所在屏幕的缩放：副屏常和主屏不同，一律用主屏换算会错位。"""
        scr = QGuiApplication.screenAt(pt) or QGuiApplication.primaryScreen()
        return float(scr.devicePixelRatio()) if scr is not None else self._dpr

    def _to_image(self, sel: QRect) -> QRect:
        """控件局部选区 → 冻结底图坐标（物理像素，相对虚拟桌面原点）。"""
        g = self.geometry().topLeft()
        d = self._dpr_at(sel.center() + g)
        return QRect(int((sel.x() + g.x()) * d) - self._vx,
                     int((sel.y() + g.y()) * d) - self._vy,
                     max(1, int(sel.width() * d)),
                     max(1, int(sel.height() * d)))

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.drawPixmap(self.rect(), self._pm)
        p.fillRect(self.rect(), QColor(6, 8, 12, 125))
        hint = self._hint
        p.setPen(QColor(INK))
        f = p.font()
        f.setPixelSize(13)
        p.setFont(f)
        tw = p.fontMetrics().horizontalAdvance(hint)
        hr = QRect((self.width() - tw) // 2 - 14, 20, tw + 28, 30)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(SLIP))
        p.drawRoundedRect(hr, 15, 15)
        p.setPen(QColor(INK))
        p.drawText(hr, Qt.AlignCenter, hint)
        if self._sel is not None and not self._sel.isNull():
            s = self._sel
            src = self._to_image(s)
            p.drawPixmap(s, self._pm, src)
            p.setBrush(Qt.NoBrush)
            p.setPen(QColor(ACCENT))
            p.drawRect(s.adjusted(0, 0, -1, -1))
            label = f"{src.width()} × {src.height()} px"
            mono = QFont(FONT_MONO)
            mono.setPixelSize(10)
            p.setFont(mono)
            lw = p.fontMetrics().horizontalAdvance(label) + 14
            lr = QRect(s.left(), s.top() - 26 if s.top() >= 26 else s.bottom() + 5,
                       lw, 21)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(SLIP))
            p.drawRoundedRect(lr, 4, 4)
            p.setPen(QColor(INK))
            p.drawText(lr, Qt.AlignCenter, label)
        p.end()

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
        self._finish(self._sel.width() >= self._min_side
                     and self._sel.height() >= self._min_side)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self._finish(False)
        else:
            super().keyPressEvent(event)

    def crop(self, sel: QRect) -> QImage:
        """按逻辑选区从冻结底图取图，所见即所得。"""
        if self._pm.isNull():
            return QImage()
        return self._pm.copy(self._to_image(sel)).toImage()

    def _finish(self, ok: bool) -> None:
        if ok and self._sel is not None:
            s = self._sel.normalized()
            physical = self._to_image(s).translated(self._vx, self._vy)
            self.accepted.emit(physical, s)
        else:
            self.cancelled.emit()
        self.hide()
        self.deleteLater()


# ---------------------------------------------------------------- grid (pure)
Box = tuple[str, int, int, int, int]   # text, x, y, w, h


def _group_rows(boxes: list[Box]) -> tuple[list[list[Box]], float]:
    hs = sorted(b[4] for b in boxes if b[4] > 0)
    med_h = hs[len(hs) // 2] if hs else 14
    rows: list[list] = []
    for b in sorted(boxes, key=lambda t: t[2] + t[4] / 2):
        yc = b[2] + b[4] / 2
        hit = None
        for row in rows:
            if abs(yc - row[0]) <= max(7.0, med_h * 0.6):
                hit = row
                break
        if hit is None:
            rows.append([yc, [b]])
        else:
            hit[1].append(b)
            hit[0] = sum(i[2] + i[4] / 2 for i in hit[1]) / len(hit[1])
    return [[b for b in sorted(r[1], key=lambda t: t[1])]
            for r in sorted(rows, key=lambda r: r[0])], med_h


def grid_rows(boxes: list[Box]) -> list[list[str]]:
    """确定性网格：行按 y 中心聚类，列按单元格左缘聚类。

    识别框本身就是布局信息，这里不需要任何模型。返回 [] 表示不足两行/两列，
    调用方应提示用户重新框选而不是猜一个表。
    """
    rows, med_h = _group_rows(boxes)
    if len(rows) < 2:
        return []
    lefts = sorted(b[1] for row in rows for b in row)
    cols: list[list[float]] = []
    for x in lefts:
        if not cols or x - cols[-1][-1] > max(18.0, med_h * 1.8):
            cols.append([x])
        else:
            cols[-1].append(x)
    if len(cols) < 2:
        return []
    col_x = [sum(c) / len(c) for c in cols]
    grid: list[dict[int, str]] = []
    for row in rows:
        cells: dict[int, str] = {}
        for b in row:
            idx = min(range(len(col_x)), key=lambda i: abs(col_x[i] - b[1]))
            cells[idx] = (cells[idx] + " " + b[0]) if idx in cells else b[0]
        grid.append(cells)
    ncols = len(col_x)
    return [[cells.get(c, "") for c in range(ncols)] for cells in grid]


def rows_to_md(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    lines: list[str] = []
    for i, row in enumerate(rows):
        cells = [row[c] if c < len(row) else "" for c in range(ncols)]
        lines.append("| " + " | ".join(cells) + " |")
        if i == 0:
            lines.append("|" + "|".join([" --- "] * ncols) + "|")
    return "\n".join(lines)


def rows_to_tsv(rows: list[list[str]]) -> str:
    return "\n".join("\t".join(c.replace("\t", " ").replace("\n", " ")
                               for c in row) for row in rows)


def rows_to_csv(rows: list[list[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerows(rows)
    return buf.getvalue()


def _boxes_to_rows(boxes: list[Box]) -> str:
    if not boxes:
        return ""
    rows, med_h = _group_rows(boxes)
    out: list[str] = []
    for items in rows:
        parts: list[str] = []
        prev_right = None
        for text, x, y, w, h in items:
            if prev_right is not None:
                parts.append(" | " if x - prev_right > max(16, med_h * 1.5)
                             else " ")
            parts.append(text)
            prev_right = x + w
        out.append("".join(parts))
    return "\n".join(out)


def _visual_rows(lines: list[OcrLine]) -> str:
    words: list[tuple[str, tuple[int, int, int, int]]] = []
    for line in lines:
        words.extend(line.words)
    if not words:
        return "\n".join(line.text for line in lines)
    heights = [b[3] for _, b in words if b[3] > 0]
    med_h = sorted(heights)[len(heights) // 2] if heights else 14
    rows: list[list[tuple[str, tuple[int, int, int, int]]]] = []
    for word, box in sorted(words, key=lambda w: (w[1][1] + w[1][3] / 2,
                                                  w[1][0])):
        yc = box[1] + box[3] / 2
        target = None
        for row in rows[-3:]:
            yc0 = sum(b[1] + b[3] / 2 for _, b in row) / len(row)
            if abs(yc - yc0) <= max(7.0, med_h * 0.55):
                target = row
                break
        if target is None:
            rows.append([(word, box)])
        else:
            target.append((word, box))
    out: list[str] = []
    last_bottom = None
    for row in rows:
        row.sort(key=lambda w: w[1][0])
        parts: list[str] = []
        prev_right = None
        for word, box in row:
            if prev_right is not None:
                gap = box[0] - prev_right
                parts.append(" | " if gap > max(16, med_h * 1.3) else " ")
            parts.append(word)
            prev_right = box[0] + box[2]
        top = min(b[1] for _, b in row)
        if last_bottom is not None and top - last_bottom > med_h * 1.15:
            out.append("")
        out.append("".join(parts).strip())
        last_bottom = max(b[1] + b[3] for _, b in row)
    return "\n".join(out)


# ---------------------------------------------------------------- text (pure)
def _reading_order(blocks: list[TextBlock]) -> list[TextBlock]:
    rows: list[list[TextBlock]] = []
    for b in sorted(blocks, key=lambda b: (b.rect[1], b.rect[0])):
        for row in rows:
            ref = row[0]
            overlap = (min(ref.rect[1] + ref.rect[3], b.rect[1] + b.rect[3])
                       - max(ref.rect[1], b.rect[1]))
            if overlap > 0.5 * min(ref.rect[3], b.rect[3]):
                row.append(b)
                break
        else:
            rows.append([b])
    return [b for row in rows
            for b in sorted(row, key=lambda b: b.rect[0])]


def refine_blocks(blocks: list[TextBlock], target_lang: str) -> list[TextBlock]:
    """与实时链路同一套后处理：拼行 → 合段落 → 过滤 → 还原阅读序。"""
    lines = group_lines(blocks)
    paragraphs = merge_paragraphs(lines)
    kept = [b for b in paragraphs
            if should_translate(b.text, target_lang)
            and not looks_like_code(b.text)]
    return _reading_order(kept)


def blocks_from_ocr(lines: list[OcrLine]) -> list[TextBlock]:
    return [TextBlock(rect=line.rect, text=line.text) for line in lines
            if line.text.strip()]


def blocks_to_boxes(blocks: list[TextBlock]) -> list[Box]:
    return [(b.text, b.rect[0], b.rect[1], b.rect[2], b.rect[3])
            for b in blocks]


def inplace_items(arr: np.ndarray, blocks: list[TextBlock],
                  outs: list[str]) -> list[OverlayItem]:
    """原位翻译的绘制清单：每块一条，底衬/字色/贴片/字号都从选区底图采样。

    译文为空或与原文相同的块跳过：引擎降级回填原文时，不必把同一句话
    原位重写一遍，也不留盖了又画的痕迹。
    """
    h, w = arr.shape[:2]
    items: list[OverlayItem] = []
    for i, (blk, tgt) in enumerate(zip(blocks, outs)):
        tgt = (tgt or "").strip()
        if not tgt or tgt == blk.text.strip():
            continue
        x, y, bw, bh = blk.rect
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(w, int(x + bw)), min(h, int(y + bh))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        rect = (x0, y0, x1 - x0, y1 - y0)
        items.append(OverlayItem(
            rid=i + 1,
            rect=rect,
            text=tgt,
            fg=text_color(arr, rect),
            bg=sample_bg_color(arr, rect),
            rev=i + 1,
            patch=bgra_to_qimage(edge_patch(arr, rect)),
            src_px=src_px_of(blk),
        ))
    return items


def paint_inplace(arr: np.ndarray, items: list[OverlayItem]) -> QImage:
    """把绘制清单画到选区底图的副本上，返回译文图（GUI 线程调用）。

    渲染直接复用实时覆盖层的 paint_items（替换式皮肤）：有横向插值贴片
    就铺贴片，否则用采样底色的圆角底衬盖掉原文，再以采样字色写译文；
    字号以原文字号为上限，放不下逐档缩小。
    """
    img = bgra_to_qimage(arr)
    if img is None or not items:
        return img
    h, w = arr.shape[:2]
    painter = QPainter(img)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    paint_items(painter, items, QRectF(0, 0, w, h))
    painter.end()
    return img


def render_inplace(arr: np.ndarray, blocks: list[TextBlock],
                   outs: list[str]) -> tuple[QImage, int]:
    """建清单并画回底图，返回 (译文图, 实际替换块数)。离屏合成与单测入口。"""
    items = inplace_items(arr, blocks, outs)
    return paint_inplace(arr, items), len(items)


def initial_channel(mode: str) -> str:
    """快车道负责翻译与原位翻译，密车道负责表格。"""
    return "dense" if mode == "table" else "fast"


def fast_lane_empty(lines: list[OcrLine], text: str) -> bool:
    return not text.strip() or len(lines) == 0


# ---------------------------------------------------------------- panel
class LensPanel(QWidget):
    capture_begin = Signal()
    capture_end = Signal(bool)
    delivery = Signal(int, str, object)   # job, kind, payload

    def __init__(self, service, engine_manager, get_target) -> None:
        super().__init__(None)
        self.service = service
        self.mgr = engine_manager
        self.get_target = get_target
        self.setWindowFlags(Qt.Tool)
        self.setWindowTitle("transE · 框选翻译")
        self.resize(980, 700)
        self.setMinimumSize(820, 560)

        self.overlay: LensOverlay | None = None
        self.image: QImage | None = None
        self._arr = None
        self._fast_lines: list[OcrLine] = []
        self._plain_text = ""
        self._layout_text = ""
        self._result_text = ""
        self._result_image: QImage | None = None
        self._result_meta = ""
        self._ocr_line = ""
        self._tsv = ""
        self._csv = ""
        self._mode = "translate"
        self._job = 0
        self._inflight: set[str] = set()
        self._pending: dict[str, tuple[int, object]] = {}
        self._gate_lock = threading.Lock()
        self._capturing = False
        self._had_panel = False
        self._own_rects: list[tuple[int, int, int, int]] = []
        self._ref_crops: list[tuple[tuple[int, int, int, int], np.ndarray]] = []
        self._settle_tries = 0
        self._quitting = False
        self._ocr: WindowsOcr | None = None
        self._ocr_error = ""
        self._ocr_lock = threading.Lock()
        self._rapid_lock = threading.Lock()

        self.delivery.connect(self._deliver)
        self._build_ui()

    # ---------------------------------------------------------------- ui
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        head = QHBoxLayout()
        brand = QLabel("LENS")
        brand.setObjectName("brand")
        head.addWidget(brand)
        sub = QLabel("框选翻译 · 双通道 OCR · 本地 Hy-MT3")
        sub.setObjectName("sub")
        head.addWidget(sub)
        head.addStretch(1)
        self.status = QLabel("等待框选")
        self.status.setObjectName("status")
        head.addWidget(self.status)
        root.addLayout(head)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        self.btn_translate = QPushButton("翻译")
        self.btn_inplace = QPushButton("原位翻译")
        self.btn_inplace.setToolTip(
            "把选区图片里的原文直接替换成译文并生成译文图，可复制图片或保存 PNG")
        self.btn_table = QPushButton("提取表格")
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        for i, (btn, mode) in enumerate(((self.btn_translate, "translate"),
                                         (self.btn_inplace, "inplace"),
                                         (self.btn_table, "table"))):
            btn.setCheckable(True)
            btn.setObjectName("mode")
            btn.setCursor(Qt.PointingHandCursor)
            self.mode_group.addButton(btn, i)
            btn.clicked.connect(lambda _=False, m=mode: self.run_mode(m))
            tools.addWidget(btn)
        self.btn_translate.setChecked(True)
        tools.addSpacing(8)
        self.btn_select = QPushButton("重新框选")
        self.btn_select.setObjectName("action")
        self.btn_select.setCursor(Qt.PointingHandCursor)
        self.btn_select.clicked.connect(self.start_capture)
        tools.addWidget(self.btn_select)
        tools.addStretch(1)

        # 分段键：结果 / OCR 原文
        self.tab_group = QButtonGroup(self)
        self.tab_group.setExclusive(True)
        self.tab_btns = []
        for i, text in enumerate(("结果", "OCR 原文")):
            b = QPushButton(text)
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            self.tab_group.addButton(b, i)
            b.clicked.connect(lambda _=False, k=i: self.show_tab(k))
            tools.addWidget(b)
            self.tab_btns.append(b)
        self.tab_btns[0].setChecked(True)
        tools.addSpacing(8)
        self.btn_copy = QPushButton("复制译文")
        self.btn_copy.setObjectName("ghost")
        self.btn_copy.setCursor(Qt.PointingHandCursor)
        self.btn_copy.setEnabled(False)
        self.btn_copy.clicked.connect(self.copy_result)
        tools.addWidget(self.btn_copy)
        self.btn_save = QPushButton("保存图片…")
        self.btn_save.setObjectName("ghost")
        self.btn_save.setCursor(Qt.PointingHandCursor)
        self.btn_save.setEnabled(False)
        self.btn_save.setVisible(False)
        self.btn_save.clicked.connect(self.save_image)
        tools.addWidget(self.btn_save)
        self.btn_copy_csv = QPushButton("复制 CSV")
        self.btn_copy_csv.setObjectName("ghost")
        self.btn_copy_csv.setCursor(Qt.PointingHandCursor)
        self.btn_copy_csv.setEnabled(False)
        self.btn_copy_csv.clicked.connect(self.copy_csv)
        self.btn_copy_csv.setVisible(False)
        tools.addWidget(self.btn_copy_csv)
        self.btn_copy_src = QPushButton("复制原文")
        self.btn_copy_src.setObjectName("ghost")
        self.btn_copy_src.setCursor(Qt.PointingHandCursor)
        self.btn_copy_src.setEnabled(False)
        self.btn_copy_src.clicked.connect(self.copy_source)
        tools.addWidget(self.btn_copy_src)
        root.addLayout(tools)

        # 识别信息：一行小字，夹在工具条和内容之间，不占内容高度
        self.meta = QLabel("")
        self.meta.setObjectName("meta")
        self.meta.setWordWrap(True)
        root.addWidget(self.meta)

        body = QHBoxLayout()
        body.setSpacing(16)
        left = QVBoxLayout()
        left.setSpacing(8)
        self.preview = QLabel("框选一块屏幕内容\n\nCtrl+Alt+Q 重新框选")
        self.preview.setObjectName("preview")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumWidth(330)
        self.preview.setMaximumWidth(430)
        self.preview.setMinimumHeight(260)
        self.preview.setWordWrap(True)
        left.addWidget(self.preview, 1)
        body.addLayout(left, 1)

        # 结果 / OCR 原文：原来是 QTabWidget，页签栏把右侧内容的顶边顶低了一截，
        # 左预览卡和右内容区怎么都对不齐。改成工具条上的分段键 + 堆栈，
        # 两列都从 body 的顶边开始、到 body 的底边结束。
        self.stack = QStackedWidget()
        self.stack.setObjectName("stack")
        self.result = QTextBrowser()
        self.result.setObjectName("result")
        self.raw = QPlainTextEdit()
        self.raw.setObjectName("raw")
        self.raw.setReadOnly(True)
        self.raw.setPlaceholderText("框选之后，这里是 OCR 认出来的原文。")
        self.result.setHtml(
            f"<span style='color:{INK_FAINT}'>框选之后，译文出现在这里。</span>")
        self.result_img = QLabel()
        self.result_img.setObjectName("resultImg")
        self.result_img.setAlignment(Qt.AlignCenter)
        self.stack.addWidget(self.result)
        self.stack.addWidget(self.raw)
        self.stack.addWidget(self.result_img)
        body.addWidget(self.stack, 2)
        root.addLayout(body, 1)

        self.setStyleSheet(f"""
            QWidget {{ background: {SLIP}; color: {INK};
                       font-family: "{FONT_UI}"; font-size: 13px; }}
            QLabel#brand {{ color: {ACCENT_TEXT}; font-size: 11px;
                            font-weight: 700; letter-spacing: 3px; }}
            QLabel#sub {{ color: {INK_DIM}; font-size: 12px; }}
            QLabel#status {{ color: {INK_DIM}; font-family: "{FONT_MONO}";
                             font-size: 10px; }}
            QLabel#preview {{ background: {SLIP_2}; border: 1px solid {SLIP_LINE};
                              border-radius: {R4}px; color: {INK_FAINT};
                              font-size: 12px; }}
            QLabel#meta {{ color: {INK_FAINT}; font-size: 10px;
                           font-family: "{FONT_MONO}"; }}
            QLabel#resultImg {{ background: {SLIP_2};
                                border: 1px solid {SLIP_LINE};
                                border-radius: {R4}px; }}
            QPushButton#mode {{ background: transparent; color: {INK_DIM};
                                border: 1px solid {SLIP_LINE};
                                border-radius: {R3}px; padding: 6px 14px; }}
            QPushButton#mode:hover {{ color: {INK}; border-color: {INK_FAINT}; }}
            QPushButton#mode:checked {{ background: {SLIP_2}; color: {INK};
                                        border-color: {ACCENT}; }}
            QPushButton#action {{ background: {ACCENT}; color: #fff;
                                  border: none; border-radius: {R3}px;
                                  padding: 7px 14px; font-weight: 600; }}
            QPushButton#action:hover {{ background: {ACCENT_HOVER}; }}
            QPushButton#ghost {{ background: {SLIP_2}; color: {INK_DIM};
                                 border: 1px solid {SLIP_LINE};
                                 border-radius: {R3}px; padding: 6px 12px; }}
            QPushButton#ghost:hover {{ color: {INK}; border-color: {INK_FAINT}; }}
            QPushButton#ghost:disabled {{ color: {INK_FAINT}; }}
            /* 分段键：两枚薄键贴在一起，用底色区分选中，不打朱砂 */
            QPushButton#seg {{ background: transparent; color: {INK_DIM};
                               border: 1px solid {SLIP_LINE};
                               padding: 5px 13px; }}
            QPushButton#seg:hover {{ color: {INK}; }}
            QPushButton#seg:checked {{ background: {SLIP_2}; color: {INK}; }}
            QTextBrowser#result {{ background: {SLIP_2};
                                   border: 1px solid {SLIP_LINE};
                                   border-radius: {R4}px;
                                   padding: 14px; color: {INK};
                                   selection-background-color: {ACCENT}; }}
            QPlainTextEdit#raw {{ background: {SLIP_2};
                                  border: 1px solid {SLIP_LINE};
                                  border-radius: {R4}px;
                                  padding: 14px; color: {INK_DIM};
                                  font-family: "{FONT_MONO}"; font-size: 12px; }}
        """)

    # ---------------------------------------------------------------- capture
    def _virtual_metrics(self) -> tuple[int, int, int, int]:
        u = win32.user32
        return (u.GetSystemMetrics(76), u.GetSystemMetrics(77),
                u.GetSystemMetrics(78), u.GetSystemMetrics(79))

    def _grab_virtual(self) -> np.ndarray:
        vx, vy, vw, vh = self._virtual_metrics()
        cap = win32.ScreenCapturer(vw, vh)
        try:
            return cap.grab(vx, vy)
        finally:
            cap.close()

    def _own_window_rects(self) -> list[tuple[int, int, int, int]]:
        """本进程当前可见的顶层窗口在底图坐标系里的矩形（物理像素）。

        冻结底图前记下来，用来确认这些窗口真的已经从屏幕上消失——hide()
        只是发出隐藏请求，合成器落地要晚几帧，固定等 80ms 并不稳。
        """
        vx, vy, vw, vh = self._virtual_metrics()
        out: list[tuple[int, int, int, int]] = []
        for w in QApplication.topLevelWidgets():
            if not w.isVisible():
                continue
            scr = w.screen() or QGuiApplication.primaryScreen()
            dpr = scr.devicePixelRatio() if scr is not None else 1.0
            g = w.frameGeometry()
            x0 = int(g.x() * dpr) - vx
            y0 = int(g.y() * dpr) - vy
            x1 = int((g.x() + g.width()) * dpr) - vx
            y1 = int((g.y() + g.height()) * dpr) - vy
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(vw, x1), min(vh, y1)
            if x1 - x0 >= 8 and y1 - y0 >= 8:
                out.append((x0, y0, x1, y1))
        return out

    def _own_on_top(self, rect: tuple[int, int, int, int]) -> bool:
        """这块区域上最上层的窗口是不是本进程的。

        被别的软件挡住的自家窗口不在画面里，隐藏前后这块区域本来就不会变，
        不排除掉的话每次热键框选都要白等几轮。
        """
        vx, vy = self._virtual_metrics()[:2]
        x0, y0, x1, y1 = rect
        pts = [((x0 + x1) // 2, (y0 + y1) // 2),
               (x0 + (x1 - x0) // 4, y0 + (y1 - y0) // 4),
               (x0 + (x1 - x0) * 3 // 4, y0 + (y1 - y0) // 4),
               (x0 + (x1 - x0) // 4, y0 + (y1 - y0) * 3 // 4),
               (x0 + (x1 - x0) * 3 // 4, y0 + (y1 - y0) * 3 // 4)]
        pid = wintypes.DWORD()
        for (px, py) in pts:
            hwnd = win32.user32.WindowFromPoint(wintypes.POINT(vx + px, vy + py))
            if not hwnd:
                continue
            win32.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == os.getpid():
                return True
        return False

    def _grab_own_reference(self) -> None:
        """记下自家窗口隐藏前的样子，用来判断它们是否真的从屏幕上消失。

        比"等画面静止"可靠：底层画面在播视频/滚动时永远不会静止，会一直
        误判成没藏好；而和自家窗口的原始像素比，只有窗口还在才会高度相似。
        """
        self._ref_crops = []
        if not self._own_rects:
            return
        frame = self._grab_virtual()
        h, w = frame.shape[:2]
        for (x0, y0, x1, y1) in self._own_rects:
            x1, y1 = min(w, x1), min(h, y1)
            if x1 - x0 < 8 or y1 - y0 < 8:
                continue
            if not self._own_on_top((x0, y0, x1, y1)):
                continue        # 被别的软件挡住：本来就不在画面里，不用等
            self._ref_crops.append(
                ((x0, y0, x1, y1), frame[y0:y1, x0:x1, :3].copy()))

    def _own_gone(self) -> bool:
        """底图里还有没有自家窗口：与隐藏前的画面比，像素基本没变就是还在。"""
        if not self._ref_crops:
            return True
        frame = self._grab_virtual()
        h, w = frame.shape[:2]
        for (x0, y0, x1, y1), ref in self._ref_crops:
            x1, y1 = min(w, x1), min(h, y1)
            if x1 - x0 < 8 or y1 - y0 < 8:
                continue
            cur = frame[y0:y1, x0:x1, :3]
            if cur.shape != ref.shape:
                continue
            same = float((cur[::4, ::4] == ref[::4, ::4]).all(axis=2).mean())
            if same > 0.9:          # 还在屏上（半透明窗口会略低，也算还在）
                return False
        return True

    def _own_still_visible(self) -> bool:
        """还有没有自家窗口留在屏幕上（正常情况下此刻应该全部隐藏）。"""
        return any(w.isVisible() for w in QApplication.topLevelWidgets())

    def start_capture(self) -> None:
        if self.overlay is not None:
            return
        self._had_panel = self.isVisible()
        self._own_rects = self._own_window_rects()
        self._ref_crops: list[tuple[tuple[int, int, int, int], np.ndarray]] = []
        self._grab_own_reference()
        self._settle_tries = 0
        self.hide()
        # 每次新框选都要通知主窗让位：以前靠 _capturing 判断是否发过信号，
        # 一旦它停在 True（异常路径没复位），主窗就再也不会隐藏，底图里就
        # 带着 transE 自己的界面。主窗那边记形态用的是"首次为准"，重复发安全。
        self._capturing = True
        self.capture_begin.emit()
        # 主窗/功能条藏起后系统合成有一帧延迟，等一圈事件再冻结底图
        QTimer.singleShot(80, self._show_overlay)

    def _show_overlay(self) -> None:
        if not self._capturing or self.overlay is not None:
            return
        # 兜底：还有自家窗口在屏上说明让位信号没到位（或被别的路径重新 show），
        # 补发一次让主窗再藏一遍。
        if self._own_still_visible():
            self.capture_begin.emit()
        # 底图必须干净：自家窗口还没从屏幕上消失就冻结，选区落在上面会把
        # 自己的界面当成待译内容。最多再等 6 轮（约 0.4s）就放行，避免极端
        # 情况下（半透明窗口与底层画面几乎一样）卡住框选。
        if not self._own_gone() and self._settle_tries < 6:
            self._settle_tries += 1
            QTimer.singleShot(60, self._show_overlay)
            return
        try:
            ov = LensOverlay()
        except Exception as exc:
            self._capturing = False
            if self._had_panel:
                self.show()
                self.raise_()
            else:
                self.capture_end.emit(True)
                self.show()
                self.raise_()
            self._fail_panel(f"抓屏失败：{type(exc).__name__}: {exc}")
            return
        self.overlay = ov
        ov.accepted.connect(self._on_selected)
        ov.cancelled.connect(self._on_cancelled)
        self.destroyed.connect(ov.close)
        ov.show()
        ov.raise_()
        ov.activateWindow()
        ov.setFocus()

    def _on_cancelled(self) -> None:
        self.overlay = None
        self._capturing = False
        if self._had_panel:
            self.show()
            self.raise_()
            self.activateWindow()
        else:
            self.capture_end.emit(True)

    def _on_selected(self, physical: QRect, logical: QRect) -> None:
        # 裁冻结底图，而不是在鼠标释放的瞬间重新抓屏：框选层的暗色蒙版和
        # 尺寸标签可能还没来得及从屏幕上撤掉，重新抓屏会把它们带进识别区。
        ov = self.overlay
        self.overlay = None
        self._capturing = False
        img = ov.crop(logical) if ov is not None else QImage()
        if img.isNull():
            w, h = max(1, physical.width()), max(1, physical.height())
            cap = win32.ScreenCapturer(w, h)
            try:
                arr = cap.grab(physical.x(), physical.y())
            finally:
                cap.close()
            img = QImage(arr.data, w, h, arr.strides[0],
                         QImage.Format.Format_ARGB32).copy()
        self.image = img
        self._arr = qimage_bgra(img)
        self._plain_text = ""
        self._layout_text = ""
        self._result_text = ""
        self._result_image = None
        self._tsv = ""
        self._csv = ""
        self._preview_size = (img.width(), img.height())
        self.preview.setPixmap(self._scaled_preview())
        self.raw.clear()
        self.result.setHtml(
            f"<span style='color:{INK_FAINT}'>正在识别选区…</span>")
        self._sync_copy_buttons()
        # 选区是覆盖层的局部坐标：摆面板要全局坐标，否则副屏上的选区会把面板甩回主屏
        origin = ov.geometry().topLeft() if ov is not None else QPoint()
        self.show_panel_near(logical.translated(origin))
        self._job += 1
        self.run_mode(self._mode, _arr=self._arr)

    def _scaled_preview(self) -> QPixmap:
        if self.image is None:
            return QPixmap()
        pm = QPixmap.fromImage(self.image)
        return pm.scaled(max(200, self.preview.width() - 16),
                         max(180, self.preview.height() - 16),
                         Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def show_panel_near(self, logical: QRect) -> None:
        scr = (QGuiApplication.screenAt(logical.center()) or
               QGuiApplication.primaryScreen())
        avail = scr.availableGeometry()
        w, h = self.width(), self.height()
        x = logical.right() + 20
        if x + w > avail.right():
            x = logical.left() - w - 20
        if x < avail.left() + 8:
            x = max(avail.left() + 8,
                    (avail.width() - w) // 2 + avail.left())
        y = max(avail.top() + 8,
                min(logical.top() - 20, avail.bottom() - h - 8))
        self.move(QPoint(x, y))
        self.show()
        self.raise_()
        self.activateWindow()

    # ---------------------------------------------------------------- modes
    def show_tab(self, index: int) -> None:
        """切到「结果 / OCR 原文」，顺带同步分段键的选中态。

        原位翻译的「结果」是译文图（堆栈第 3 页）；其余模式仍是文本结果。
        """
        index = 0 if index <= 0 else 1
        self.tab_btns[index].setChecked(True)
        if (index == 0 and self._mode == "inplace"
                and self._result_image is not None):
            self.stack.setCurrentIndex(2)
            self._show_result_image()
        else:
            self.stack.setCurrentIndex(index)

    def run_mode(self, mode: str, _arr=None) -> None:
        self._mode = mode
        for btn, m in ((self.btn_translate, "translate"),
                       (self.btn_inplace, "inplace"),
                       (self.btn_table, "table")):
            btn.setChecked(m == mode)
        arr = _arr if _arr is not None else self._arr
        if arr is None:
            self.result.setHtml(
                f"<span style='color:{INK_FAINT}'>先框选一块屏幕内容。</span>")
            return
        self._job += 1
        job = self._job
        self._result_text = ""
        self._result_image = None
        self.result_img.clear()
        self._result_meta = ""
        self._tsv = ""
        self._csv = ""
        if self.stack.currentIndex() == 2:
            self.stack.setCurrentIndex(0)
        self._sync_copy_buttons()
        if initial_channel(mode) == "dense":
            self._set_status("RapidOCR 精读中…")
            self._set_result_loading("密车道 RapidOCR 精读 + 确定性网格重建…")
            self.show_tab(0)
        elif mode == "inplace":
            self._set_status("原位翻译中…")
            self._set_result_loading("识别选区，并把译文画回原图…")
            self.show_tab(0)
        else:
            self._set_status("翻译中…")
            self._set_result_loading("识别选区并翻译…")
        buf = arr.copy()
        if not self._claim(job, buf, mode):
            # 同一模式已经在跑：不再叠第二条线程（每份 arr.copy() 都是整屏图，
            # 同时跑全屏 OCR + 翻译/网格重建会把 CPU 和内存叠起来）。这一份已记为
            # pending，等它跑完由 _work 的 finally 接力。
            return
        self._start_work(job, buf, mode)

    def _start_work(self, job: int, arr, mode: str) -> None:
        """起线程。占位由 _claim / _release 在锁内完成，这里只管 spawn。"""
        try:
            threading.Thread(target=self._work, args=(job, arr, mode),
                             daemon=True, name=f"lens-{mode}").start()
        except Exception:
            # 起不来（句柄/内存耗尽）：占位必须放掉。否则这个模式永远显示
            # "在跑"，之后每次框选都只进 _pending，再也不会有结果
            get_logger("lens").error("起 %s 线程失败，释放占位", mode, exc_info=True)
            self._release(mode)

    def _claim(self, job: int, arr, mode: str) -> bool:
        """占住这个模式；已在跑就把这份记为 pending。

        必须在锁里做完"查 + 占"：GUI 线程（run_mode）和刚跑完的 worker
        （_work 的 finally）会同时改 _inflight/_pending。原来的写法是先
        discard 再 pop，两步之间 GUI 线程看到"没在跑"就会自己起一条，
        紧接着 finally 又把 pending 起一条——同模式两条整屏线程并发。
        """
        with self._gate_lock:
            if mode in self._inflight:
                self._pending[mode] = (job, arr)
                return False
            self._inflight.add(mode)
            return True

    def _release(self, mode: str):
        """释放模式并原子地领走下一份；返回 (job, arr) 或 None。

        领走时顺手把 _inflight 占回去，避免"释放"与"GUI 又起一条"之间
        出现空窗。
        """
        with self._gate_lock:
            self._inflight.discard(mode)
            if self._quitting:
                self._pending.pop(mode, None)
                return None
            nxt = self._pending.pop(mode, None)
            if nxt is not None:
                self._inflight.add(mode)
            return nxt

    def _set_status(self, text: str) -> None:
        self.status.setText(text)

    def _set_result_loading(self, text: str) -> None:
        self.result.setHtml(
            f"<span style='color:{INK_FAINT}'>{html.escape(text)}</span>")

    def _work(self, job: int, arr, mode: str) -> None:
        try:
            if mode == "table":
                self._work_table(job, arr)
            elif mode == "inplace":
                self._work_inplace(job, arr)
            else:
                self._work_translate(job, arr)
        except Exception as exc:
            self.delivery.emit(job, "error",
                               {"text": f"{type(exc).__name__}: {exc}"})
        finally:
            nxt = self._release(mode)
            if nxt is not None:
                self._start_work(nxt[0], nxt[1], mode)

    # ---------------------------------------------------------------- lanes
    def _win_ocr(self) -> WindowsOcr | None:
        with self._ocr_lock:
            if self._ocr is not None:
                return self._ocr
            if self._ocr_error:
                return None
            try:
                self._ocr = WindowsOcr("en-US")
            except Exception as exc:
                self._ocr_error = f"{type(exc).__name__}: {exc}"
            return self._ocr

    def _read_fast(self, arr) -> tuple[list[OcrLine], float, str]:
        t0 = time.perf_counter()
        ocr = self._win_ocr()
        if ocr is None:
            return [], 0.0, self._ocr_error or "Windows OCR 不可用"
        try:
            lines = ocr.recognize_bgra(arr, origin=(0, 0))
        except Exception as exc:
            return [], 0.0, f"{type(exc).__name__}: {exc}"
        return lines, (time.perf_counter() - t0) * 1000, ""

    def _dense(self, arr) -> tuple[list[TextBlock], float]:
        eng = shared_engine()
        bgr = arr[:, :, :3]
        with self._rapid_lock:
            t0 = time.perf_counter()
            blocks = eng.run(bgr)
            ms = (time.perf_counter() - t0) * 1000
        return blocks, ms

    # ---------------------------------------------------------------- workers
    def _work_translate(self, job: int, arr) -> None:
        target = self.get_target() or "zh"
        lines, fast_ms, fast_err = self._read_fast(arr)
        blocks = blocks_from_ocr(lines)
        refined = refine_blocks(blocks, target) if blocks else []
        channel = "fast"
        ocr_ms = fast_ms
        plain = "\n".join(line.text for line in lines).strip()
        if fast_lane_empty(lines, plain) or not refined:
            dense_blocks, dense_ms = self._dense(arr)
            refined = refine_blocks(dense_blocks, target)
            channel = "dense"
            ocr_ms = dense_ms
        src_lines = [b.text for b in refined if b.text.strip()][:40]
        layout = _visual_rows(lines).strip() or plain
        if not src_lines and plain:
            src_lines = [plain[:2000]]
        self.delivery.emit(job, "raw", {
            "plain": plain, "layout": layout,
            "ocr": self._ocr_meta(channel, ocr_ms, len(lines), fast_err),
        })
        if not src_lines:
            self.delivery.emit(job, "error", {
                "text": "选区里没有可翻译的文字。纯图标/照片请换个区域或框小一点。"})
            return
        t0 = time.perf_counter()
        out, info = translate_with_stats(self.service, src_lines, target)
        wall = (time.perf_counter() - t0) * 1000
        engine = str(info.get("engine", "") or "-").replace(
            "local:", "").replace("glossary+", "词表+")
        if engine == "cache":
            engine = "缓存"
        meta = (f"{self._preview_size[0]}×{self._preview_size[1]} px · "
                f"{channel} {ocr_ms:.0f} ms · {len(src_lines)} 段 · "
                f"{engine} {wall:.0f} ms")
        self.delivery.emit(job, "translation", {
            "source": "\n".join(src_lines),
            "output": "\n".join(out),
            "meta": meta,
            "channel": channel,
        })

    def _work_table(self, job: int, arr) -> None:
        blocks, dense_ms = self._dense(arr)
        boxes = blocks_to_boxes(blocks)
        rows = grid_rows(boxes)
        layout = _boxes_to_rows(boxes)
        self.delivery.emit(job, "raw", {
            "plain": "\n".join(b.text for b in blocks).strip(),
            "layout": layout,
            "ocr": self._ocr_meta("dense", dense_ms, len(blocks), ""),
        })
        if not rows:
            self.delivery.emit(job, "error", {
                "text": "没有识别出两行以上的网格。表格需要较清晰的框线/列间距；"
                        "也可以切到「翻译」直接读文字。"})
            return
        md = rows_to_md(rows)
        ncols = max(len(r) for r in rows)
        meta = (f"{self._preview_size[0]}×{self._preview_size[1]} px · "
                f"dense {dense_ms:.0f} ms · {len(rows)}×{ncols} 网格 · "
                f"TSV / CSV 已就绪")
        self.delivery.emit(job, "table", {
            "md": md,
            "tsv": rows_to_tsv(rows),
            "csv": rows_to_csv(rows),
            "rows": len(rows),
            "cols": ncols,
            "meta": meta,
        })

    def _work_inplace(self, job: int, arr) -> None:
        """原位翻译：OCR → 逐块翻译 → 生成绘制清单，交 GUI 线程画回底图。"""
        target = self.get_target() or "zh"
        lines, fast_ms, fast_err = self._read_fast(arr)
        blocks = blocks_from_ocr(lines)
        refined = refine_blocks(blocks, target) if blocks else []
        channel = "fast"
        ocr_ms = fast_ms
        plain = "\n".join(line.text for line in lines).strip()
        if fast_lane_empty(lines, plain) or not refined:
            dense_blocks, dense_ms = self._dense(arr)
            refined = refine_blocks(dense_blocks, target)
            channel = "dense"
            ocr_ms = dense_ms
        blocks_used = [b for b in refined if b.text.strip()]
        src_lines = [b.text for b in blocks_used]
        layout = _visual_rows(lines).strip() or plain
        self.delivery.emit(job, "raw", {
            "plain": plain, "layout": layout,
            "ocr": self._ocr_meta(channel, ocr_ms, len(lines), fast_err),
        })
        if not src_lines:
            self.delivery.emit(job, "error", {
                "text": "选区里没有可替换的文字。纯图标/照片请换个区域或框小一点。"})
            return
        out: list[str] = []
        info: dict = {}
        t0 = time.perf_counter()
        # 分小批送翻译：整页截图可能有上百块，一次塞给引擎又慢又容易超时
        for start in range(0, len(src_lines), 48):
            part, info = translate_with_stats(
                self.service, src_lines[start:start + 48], target)
            out.extend(part)
        wall = (time.perf_counter() - t0) * 1000
        if len(out) != len(src_lines):
            self.delivery.emit(job, "error", {
                "text": f"翻译结果数量不符（{len(out)} != {len(src_lines)}），"
                        "未生成译文图。"})
            return
        items = inplace_items(arr, blocks_used, out)
        if not items:
            self.delivery.emit(job, "error", {
                "text": "没有可替换的译文：文字可能已是目标语言，"
                        "或翻译引擎尚未就绪。"})
            return
        engine = str(info.get("engine", "") or "-").replace(
            "local:", "").replace("glossary+", "词表+")
        if engine == "cache":
            engine = "缓存"
        meta = (f"{channel} {ocr_ms:.0f} ms · {len(items)}/{len(src_lines)} 块 · "
                f"{engine} {wall:.0f} ms")
        self.delivery.emit(job, "inplace", {
            "arr": arr,
            "items": items,
            "source": "\n".join(src_lines),
            "output": "\n".join(out),
            "meta": meta,
            "channel": channel,
            "drawn": len(items),
            "total": len(src_lines),
        })

    # ---------------------------------------------------------------- deliver
    @staticmethod
    def _ocr_meta(channel: str, ms: float, lines: int, err: str) -> str:
        name = "WinOCR 快车道" if channel == "fast" else "RapidOCR 密车道"
        base = f"{name} {ms:.0f} ms · {lines} 行"
        if err:
            base += f" · {err[:60]}"
        return base

    def _deliver(self, job: int, kind: str, data: dict) -> None:
        if job != self._job:
            return
        if kind == "raw":
            self._plain_text = data.get("plain", "")
            self._layout_text = data.get("layout", "")
            self.raw.setPlainText(self._layout_text or self._plain_text)
            self._ocr_line = data.get("ocr", "")
            self.btn_copy_src.setEnabled(bool(self._plain_text))
            self._refresh_meta()
            return
        if kind == "error":
            self.status.setText("失败")
            self.result.setHtml(
                f"<span style='color:{ACCENT_HI}'>"
                f"{html.escape(data.get('text', ''))}</span>")
            self._refresh_meta()
            return
        if kind == "table":
            self._result_text = data["md"]
            self._tsv = data["tsv"]
            self._csv = data["csv"]
            self.result.setMarkdown(data["md"])
            self._result_meta = data["meta"]
            self.status.setText(
                f"{data['rows']}×{data['cols']} 网格 · TSV/CSV 可复制")
            self._sync_copy_buttons()
            self._refresh_meta()
            return
        if kind == "translation":
            self._result_text = data["output"]
            src = html.escape(data["source"][:2400]).replace("\n", "<br>")
            dst = html.escape(data["output"]).replace("\n", "<br>")
            self.result.setHtml(
                f"<div style='color:{INK_FAINT};font-size:11px;"
                f"letter-spacing:1px'>原文</div>"
                f"<div style='color:{INK_DIM};line-height:150%'>{src}</div>"
                f"<div style='height:14px'></div>"
                f"<div style='color:{ACCENT_HI};font-size:11px;"
                f"letter-spacing:1px'>译文</div>"
                f"<div style='color:{INK};font-size:15px;line-height:155%'>"
                f"{dst}</div>")
            self._result_meta = data["meta"]
            self.status.setText(
                f"翻译完成 · {data['channel']} 车道")
            self._sync_copy_buttons()
            self._refresh_meta()
            return
        if kind == "inplace":
            self._result_image = paint_inplace(data["arr"], data["items"])
            self._result_text = data.get("output", "")
            self._result_meta = data["meta"]
            self.status.setText(
                f"原位翻译完成 · {data['channel']} 车道 · "
                f"{data['drawn']}/{data['total']} 块已替换")
            self._sync_copy_buttons()
            self._refresh_meta()
            idx = self.stack.currentIndex()
            if idx == 0:
                self.show_tab(0)          # 结果页切到译文图
            elif idx == 2:
                self._show_result_image()
            return

    def _fail_panel(self, msg: str) -> None:
        self._set_status("失败")
        self._set_result_loading(msg)

    def _refresh_meta(self) -> None:
        parts = []
        if getattr(self, "_preview_size", None):
            parts.append(f"{self._preview_size[0]} × {self._preview_size[1]} px")
        if getattr(self, "_ocr_line", ""):
            parts.append(self._ocr_line)
        if getattr(self, "_result_meta", ""):
            parts.append(self._result_meta)
        self.meta.setText("\n".join(parts))

    def _sync_copy_buttons(self) -> None:
        table = self._mode == "table" and bool(self._tsv)
        inplace = self._mode == "inplace"
        if table:
            label = "复制 TSV"
        elif inplace:
            label = "复制图片"
        else:
            label = "复制译文"
        has_image = (self._result_image is not None
                     and not self._result_image.isNull())
        self.btn_copy.setText(label)
        self.btn_copy.setEnabled(
            (has_image if inplace else bool(self._result_text)) or bool(self._tsv))
        self.btn_save.setVisible(inplace)
        self.btn_save.setEnabled(has_image)
        self.btn_copy_csv.setVisible(table)
        self.btn_copy_csv.setEnabled(bool(self._csv))
        self.btn_copy_src.setEnabled(bool(self._plain_text))

    # ---------------------------------------------------------------- copy
    def _toast(self, btn: QPushButton, text: str, back: str) -> None:
        btn.setText(text)
        # 带接收者上下文：按钮先被销毁时回调自动作废
        QTimer.singleShot(1100, btn, lambda: btn.setText(back))

    def copy_result(self) -> None:
        if self._mode == "inplace":
            img = self._result_image
            if img is None or img.isNull():
                return
            QGuiApplication.clipboard().setImage(img)
            self._toast(self.btn_copy, "已复制", "复制图片")
            return
        body = self._tsv if self._mode == "table" and self._tsv else self._result_text
        if not body:
            return
        QGuiApplication.clipboard().setText(body)
        back = "复制 TSV" if self._mode == "table" else "复制译文"
        self._toast(self.btn_copy, "已复制", back)

    def save_image(self) -> None:
        img = self._result_image
        if img is None or img.isNull():
            return
        out_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "translated")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError:
            pass
        stamp = time.strftime("%Y%m%d_%H%M%S")
        start = os.path.join(out_dir, f"transE_译文_{stamp}.png")
        path, _ = QFileDialog.getSaveFileName(
            self, "保存译文图", start, "PNG 图片 (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        if img.save(path, "PNG"):
            self._set_status(f"已保存 · {os.path.basename(path)}")
        else:
            self._set_status("保存失败：无法写入该路径")

    def copy_csv(self) -> None:
        if not self._csv:
            return
        QGuiApplication.clipboard().setText(self._csv)
        self._toast(self.btn_copy_csv, "已复制", "复制 CSV")

    def copy_source(self) -> None:
        body = self._plain_text or self._layout_text
        if not body:
            return
        QGuiApplication.clipboard().setText(body)
        self._toast(self.btn_copy_src, "已复制", "复制原文")

    # ---------------------------------------------------------------- lifecycle
    def _show_result_image(self) -> None:
        """译文图按结果区大小等比缩放显示；小图保持原尺寸，不放大。"""
        img = self._result_image
        if img is None or img.isNull():
            self.result_img.clear()
            return
        box_w = max(120, self.stack.width() - 36)
        box_h = max(120, self.stack.height() - 36)
        if img.width() > box_w or img.height() > box_h:
            pm = QPixmap.fromImage(img).scaled(
                box_w, box_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        else:
            pm = QPixmap.fromImage(img)
        self.result_img.setPixmap(pm)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        stack = getattr(self, "stack", None)
        if stack is not None and stack.currentIndex() == 2:
            self._show_result_image()
        # 预览图按预览卡当前大小等比缩放：_on_selected 里首次缩放时面板还没 show，
        # 量到的是没布局前的旧宽度，窗口真正显示/变大后不重算就会把图裁掉两边。
        prev = getattr(self, "preview", None)
        if prev is not None and self.image is not None and not self.image.isNull():
            self.preview.setPixmap(self._scaled_preview())

    def closeEvent(self, event):  # noqa: N802
        if self._quitting:
            event.accept()
            return
        self.hide()
        self.capture_end.emit(True)
        event.ignore()

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def shutdown(self) -> None:
        self._quitting = True
        try:
            if self.overlay is not None:
                self.overlay.close()
                self.overlay = None
            with self._ocr_lock:
                ocr, self._ocr = self._ocr, None
            if ocr is not None:
                ocr.close()
            self.close()
        except Exception:
            pass
