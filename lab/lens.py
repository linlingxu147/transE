r"""Lens — select pixels, then translate / extract a table / explain locally.

This is the screen-understanding experiment.  It deliberately stays on the
pixel lane: the selection may be a canvas, a game, a PDF, a chart, or a table
that has no accessible text.  Windows.Media.Ocr turns the region into text in
tens of milliseconds; Hy-MT3 translates it, and Qwen2.5-1.5B (local GGUF)
handles table reconstruction and explanation.  No cloud call, no upload.

Run:
    set PYTHONPATH=lab\vendor
    .venv\Scripts\python.exe lab\lens.py

Hotkey: Ctrl+Alt+K starts a new selection.  Esc cancels the selection.
"""
from __future__ import annotations

import ctypes
import html
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

LAB = Path(__file__).resolve().parent
ROOT = LAB.parent
for p in (str(LAB), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import win32  # noqa: E402

win32.set_dpi_awareness()

from PySide6.QtCore import (  # noqa: E402
    QAbstractNativeEventFilter, QPoint, QRect, Qt, QTimer, Signal,
)
from PySide6.QtGui import (  # noqa: E402
    QAction, QColor, QGuiApplication, QIcon, QImage, QPainter, QPen, QPixmap,
)
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel, QMenu,
    QPlainTextEdit, QPushButton, QSystemTrayIcon, QTabWidget, QTextBrowser,
    QVBoxLayout, QWidget,
)

import labkit  # noqa: E402

CANVAS = "#0D0F13"
WORLD = "#151920"
WORLD_2 = "#1C2129"
LINE = "#272D37"
INK = "#E4E8EF"
INK_DIM = "#8B94A3"
INK_FAINT = "#5E6673"
ACCENT = "#CE4A32"
ACCENT_HI = "#E2836A"
FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312

QWEN_SYSTEM = ("你是屏幕理解助手。只根据给出的 OCR 文本作答，用简体中文。"
               "不要编造看不见的内容；不确定时直说。")


class LensOverlay(QWidget):
    accepted = Signal(QRect, QRect)   # physical, logical
    cancelled = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                            Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self._start: QPoint | None = None
        self._sel: QRect | None = None

        u = win32.user32
        self._vx = u.GetSystemMetrics(76)
        self._vy = u.GetSystemMetrics(77)
        vw = u.GetSystemMetrics(78)
        vh = u.GetSystemMetrics(79)
        self._dpr = QGuiApplication.primaryScreen().devicePixelRatio()
        cap = win32.ScreenCapturer(vw, vh)
        arr = cap.grab(self._vx, self._vy)
        cap.close()
        img = QImage(arr.data, vw, vh, arr.strides[0],
                     QImage.Format.Format_ARGB32).copy()
        self._pm = QPixmap.fromImage(img)
        self.setGeometry(QRect(int(self._vx / self._dpr),
                               int(self._vy / self._dpr),
                               int(vw / self._dpr), int(vh / self._dpr)))

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.drawPixmap(self.rect(), self._pm)
        p.fillRect(self.rect(), QColor(6, 8, 12, 125))
        hint = "拖拽框选屏幕内容 · 翻译 / 表格 / 解释 · Esc 取消"
        p.setPen(QColor(INK))
        f = p.font()
        f.setPixelSize(13)
        p.setFont(f)
        tw = p.fontMetrics().horizontalAdvance(hint)
        hr = QRect((self.width() - tw) // 2 - 14, 20, tw + 28, 30)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(CANVAS))
        p.drawRoundedRect(hr, 15, 15)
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
            label = f"{src.width()} × {src.height()} px"
            p.setFont(QFontMono())
            lw = p.fontMetrics().horizontalAdvance(label) + 14
            lr = QRect(s.left(), s.top() - 26 if s.top() >= 26 else s.bottom() + 5,
                       lw, 21)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(CANVAS))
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
        self._finish(self._sel.width() >= 12 and self._sel.height() >= 12)

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self._finish(False)
        else:
            super().keyPressEvent(event)

    def _finish(self, ok: bool) -> None:
        if ok and self._sel is not None:
            s = self._sel.normalized()
            physical = QRect(int((self._vx + s.x() * self._dpr)),
                             int((self._vy + s.y() * self._dpr)),
                             max(1, int(s.width() * self._dpr)),
                             max(1, int(s.height() * self._dpr)))
            self.accepted.emit(physical, s)
        else:
            self.cancelled.emit()
        self.hide()
        self.deleteLater()


def QFontMono():
    from PySide6.QtGui import QFont
    f = QFont(FONT_MONO)
    f.setPixelSize(10)
    return f


Box = tuple[str, int, int, int, int]  # text, x, y, w, h


def _group_rows(boxes: list[Box]) -> tuple[list[list[Box]], float]:
    """Group word boxes into visual rows by vertical overlap."""
    hs = sorted(b[4] for b in boxes if b[4] > 0)
    med_h = hs[len(hs) // 2] if hs else 14
    rows: list[list] = []  # [y_center, [box, ...]]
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


def _boxes_to_rows(boxes: list[Box]) -> str:
    """Visual rows as text; join distant cells with ' | '."""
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


def _md_table_from_boxes(boxes: list[Box]) -> str:
    """Deterministic grid reconstruction: cluster cell left edges into columns,
    place each row's cells into the grid, emit a Markdown table.  No model,
    no hallucination - the recognition boxes ARE the layout."""
    rows, med_h = _group_rows(boxes)
    if len(rows) < 2:
        return ""
    lefts = sorted(b[1] for row in rows for b in row)
    cols: list[list[float]] = []
    for x in lefts:
        if not cols or x - cols[-1][-1] > max(18.0, med_h * 1.8):
            cols.append([x])
        else:
            cols[-1].append(x)
    if len(cols) < 2:
        return ""
    col_x = [sum(c) / len(c) for c in cols]
    grid: list[dict[int, str]] = []
    for row in rows:
        cells: dict[int, str] = {}
        for b in row:
            idx = min(range(len(col_x)), key=lambda i: abs(col_x[i] - b[1]))
            cells[idx] = (cells[idx] + " " + b[0]) if idx in cells else b[0]
        grid.append(cells)
    ncols = len(col_x)
    lines: list[str] = []
    for i, cells in enumerate(grid):
        lines.append("| " + " | ".join(cells.get(c, "") for c in range(ncols)) + " |")
        if i == 0:
            lines.append("|" + "|".join([" --- "] * ncols) + "|")
    return "\n".join(lines)


def _visual_rows(lines: list[labkit.OcrLine]) -> str:
    """Rebuild visual rows, separating table cells with ' | ' when the gap is
    much wider than normal word spacing.  OCR lines alone lose columns."""
    words: list[tuple[str, tuple[int, int, int, int]]] = []
    for line in lines:
        for word, box in line.words:
            words.append((word, box))
    if not words:
        return "\n".join(l.text for l in lines)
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


class LensPanel(QWidget):
    delivery = Signal(int, str, str, str)

    def __init__(self) -> None:
        super().__init__()
        self.delivery.connect(self._deliver)
        self.setWindowTitle("Lens · 屏幕理解")
        self.resize(1000, 720)
        self.setMinimumSize(860, 600)
        self.ocr = labkit.WindowsOcr("en-US")
        self.mt = labkit.LocalMt()
        self.qwen = labkit.QwenServer(port=18083)
        self.overlay: LensOverlay | None = None
        self.image: QImage | None = None
        self.lines: list[labkit.OcrLine] = []
        self.plain_text = ""
        self.layout_text = ""
        self.result_text = ""
        self.mode = "translate"
        self._job = 0
        self._quitting = False
        self._rapid = None
        self._rapid_lock = threading.Lock()
        self._build_ui()
        self._start_preload()

    # ---------------------------------------------------------------- ui
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)

        head = QHBoxLayout()
        brand = QLabel("LENS")
        brand.setObjectName("brand")
        head.addWidget(brand)
        sub = QLabel("屏幕理解 · 本地 OCR + 本地模型")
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
        self.btn_table = QPushButton("提取表格")
        self.btn_explain = QPushButton("解释")
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        for i, (btn, mode) in enumerate(((self.btn_translate, "translate"),
                                         (self.btn_table, "table"),
                                         (self.btn_explain, "explain"))):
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
        self.btn_copy = QPushButton("复制结果")
        self.btn_copy.setObjectName("ghost")
        self.btn_copy.setCursor(Qt.PointingHandCursor)
        self.btn_copy.clicked.connect(self.copy_result)
        tools.addWidget(self.btn_copy)
        root.addLayout(tools)

        body = QHBoxLayout()
        body.setSpacing(16)
        left = QVBoxLayout()
        left.setSpacing(8)
        self.preview = QLabel("框选一块屏幕内容\n\nCtrl+Alt+K 重新框选")
        self.preview.setObjectName("preview")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumWidth(360)
        self.preview.setMaximumWidth(460)
        self.preview.setMinimumHeight(260)
        self.preview.setWordWrap(True)
        left.addWidget(self.preview, 1)
        self.meta = QLabel("")
        self.meta.setObjectName("meta")
        self.meta.setWordWrap(True)
        left.addWidget(self.meta)
        body.addLayout(left, 0)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("tabs")
        self.result = QTextBrowser()
        self.result.setObjectName("result")
        self.raw = QPlainTextEdit()
        self.raw.setObjectName("raw")
        self.raw.setReadOnly(True)
        self.tabs.addTab(self.result, "结果")
        self.tabs.addTab(self.raw, "OCR 原文")
        body.addWidget(self.tabs, 1)
        root.addLayout(body, 1)

        self.setStyleSheet(f"""
            QWidget {{ background: {CANVAS}; color: {INK};
                       font-family: "{FONT_UI}"; font-size: 13px; }}
            QLabel#brand {{ color: {ACCENT_HI}; font-size: 11px;
                            font-weight: 700; letter-spacing: 3px; }}
            QLabel#sub {{ color: {INK_DIM}; font-size: 12px; }}
            QLabel#status {{ color: {INK_DIM}; font-family: "{FONT_MONO}";
                             font-size: 10px; }}
            QLabel#preview {{ background: {WORLD}; border: 1px solid {LINE};
                              border-radius: 10px; color: {INK_FAINT};
                              font-size: 12px; }}
            QLabel#meta {{ color: {INK_FAINT}; font-size: 10px;
                           font-family: "{FONT_MONO}"; }}
            QPushButton#mode {{ background: transparent; color: {INK_DIM};
                                border: 1px solid {LINE}; border-radius: 6px;
                                padding: 6px 14px; }}
            QPushButton#mode:hover {{ color: {INK}; border-color: {INK_FAINT}; }}
            QPushButton#mode:checked {{ background: {WORLD_2}; color: {INK};
                                        border-color: {ACCENT}; }}
            QPushButton#action {{ background: {ACCENT}; color: #fff;
                                  border: none; border-radius: 6px;
                                  padding: 7px 14px; font-weight: 600; }}
            QPushButton#action:hover {{ background: #DC5A40; }}
            QPushButton#ghost {{ background: {WORLD_2}; color: {INK_DIM};
                                 border: 1px solid {LINE}; border-radius: 6px;
                                 padding: 6px 12px; }}
            QPushButton#ghost:hover {{ color: {INK}; }}
            QTabWidget::pane {{ border: 1px solid {LINE}; border-radius: 8px;
                                background: {WORLD}; top: -1px; }}
            QTabBar::tab {{ background: transparent; color: {INK_DIM};
                            padding: 8px 16px; border: none; }}
            QTabBar::tab:selected {{ color: {INK}; border-bottom: 2px solid {ACCENT}; }}
            QTextBrowser#result {{ background: {WORLD}; border: none;
                                   padding: 14px; color: {INK};
                                   selection-background-color: {ACCENT}; }}
            QPlainTextEdit#raw {{ background: {WORLD}; border: none;
                                  padding: 14px; color: {INK_DIM};
                                  font-family: "{FONT_MONO}"; font-size: 12px; }}
        """)

    def _start_preload(self) -> None:
        threading.Thread(target=self.mt.load, daemon=True).start()

    # ---------------------------------------------------------------- capture
    def start_capture(self) -> None:
        if self.overlay is not None:
            return
        self.hide()
        ov = LensOverlay()
        self.overlay = ov
        ov.accepted.connect(self._on_selected)
        ov.cancelled.connect(self._on_cancelled)
        ov.show()
        ov.activateWindow()
        ov.setFocus()

    def _on_cancelled(self) -> None:
        self.overlay = None
        self.show()

    def _on_selected(self, physical: QRect, logical: QRect) -> None:
        self.overlay = None
        t0 = time.perf_counter()
        w, h = max(1, physical.width()), max(1, physical.height())
        cap = win32.ScreenCapturer(w, h)
        try:
            arr = cap.grab(physical.x(), physical.y())
        finally:
            cap.close()
        img = QImage(arr.data, w, h, arr.strides[0],
                     QImage.Format.Format_ARGB32).copy()
        self.image = img
        self._job += 1
        job = self._job
        self.status.setText("OCR 中…")
        self.result.setHtml(f"<span style='color:{INK_FAINT}'>正在识别选区…</span>")
        QApplication.processEvents()

        try:
            self.lines = self.ocr.recognize_bgra(arr, origin=(0, 0))
        except Exception as exc:
            self.lines = []
            self.result.setHtml(
                f"<span style='color:{ACCENT_HI}'>OCR 失败：{html.escape(str(exc))}</span>")
            self.status.setText("OCR 失败")
            self.show_panel_near(logical)
            return
        self.plain_text = "\n".join(l.text for l in self.lines).strip()
        self.layout_text = _visual_rows(self.lines).strip()
        self.raw.setPlainText(self.layout_text or self.plain_text)
        self.preview.setPixmap(self._scaled_preview())
        ocr_ms = (time.perf_counter() - t0) * 1000
        self._ocr_ms = ocr_ms
        self.meta.setText(
            f"{physical.width()} × {physical.height()} px\n"
            f"OCR {ocr_ms:.0f} ms · {len(self.lines)} 行 · {len(self.plain_text)} 字符\n"
            f"{'Hy-MT3 / Qwen 本地'}")
        self.status.setText(f"选区 {physical.width()}×{physical.height()} · OCR {ocr_ms:.0f} ms")
        self.show_panel_near(logical)
        if job == self._job:
            self.run_mode(self.mode)

    def _scaled_preview(self) -> QPixmap:
        if self.image is None:
            return QPixmap()
        pm = QPixmap.fromImage(self.image)
        return pm.scaled(max(200, self.preview.width() - 16),
                         max(180, self.preview.height() - 16),
                         Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def show_panel_near(self, logical: QRect) -> None:
        scr = QGuiApplication.screenAt(logical.center()) or QGuiApplication.primaryScreen()
        avail = scr.availableGeometry()
        w, h = self.width(), self.height()
        x = logical.right() + 20
        if x + w > avail.right():
            x = logical.left() - w - 20
        if x < avail.left() + 8:
            x = max(avail.left() + 8, (avail.width() - w) // 2 + avail.left())
        y = max(avail.top() + 8, min(logical.top() - 20,
                                      avail.bottom() - h - 8))
        self.move(QPoint(x, y))
        self.show()
        self.raise_()
        self.activateWindow()

    # ---------------------------------------------------------------- actions
    def run_mode(self, mode: str) -> None:
        self.mode = mode
        for btn, m in ((self.btn_translate, "translate"),
                       (self.btn_table, "table"),
                       (self.btn_explain, "explain")):
            btn.setChecked(m == mode)
        if not self.plain_text:
            self.result.setHtml(
                f"<span style='color:{INK_FAINT}'>先框选一块屏幕内容。</span>")
            return
        self._job += 1
        job = self._job
        self.result_text = ""
        self.btn_copy.setEnabled(False)
        if mode == "translate":
            self.result.setHtml(
                f"<span style='color:{INK_FAINT}'>Hy-MT3 翻译中…</span>")
            text = self.plain_text[:4000]
            threading.Thread(target=self._translate_worker,
                             args=(job, text), daemon=True).start()
        elif mode == "table":
            self.result.setHtml(
                f"<span style='color:{INK_FAINT}'>RapidOCR 精读 + 本地 Qwen 还原表格…</span>")
            self.tabs.setCurrentIndex(0)
            threading.Thread(target=self._table_worker, args=(job,),
                             daemon=True).start()
        else:
            self.result.setHtml(
                f"<span style='color:{INK_FAINT}'>本地 Qwen 正在解释…</span>")
            self.tabs.setCurrentIndex(0)
            boxes = [(w, b[0], b[1], b[2], b[3])
                     for line in self.lines for w, b in line.words]
            md = _md_table_from_boxes(boxes)
            src = (("已重建的表格网格：\n" + md + "\n\n") if md else "") + \
                  "OCR 文本：\n" + (self.plain_text or "")
            threading.Thread(target=self._qwen_worker, args=(
                job,
                "只根据下面的 OCR 文本回答：这块内容包含什么结构（表格/段落/"
                "列表）、有哪些关键字段与数字、数值之间有没有明显的合计或大"
                "小关系。不要猜测业务含义或年份，不要编造文本中没有的信息。"
                "用简体中文，3-6 句。\n\n" + src[:5000],
                320), daemon=True).start()

    def _translate_worker(self, job: int, text: str) -> None:
        try:
            out, name, ms = self.mt.translate(text, labkit.target_lang(text))
            self.delivery.emit(job, "translate", out, f"{name} · {ms:.0f} ms")
        except Exception as exc:
            self.delivery.emit(job, "error", f"{type(exc).__name__}: {exc}", "")

    def _rapid_ocr(self) -> tuple[list[Box], float]:
        """Dense re-read with RapidOCR (ONNX, local).  Windows OCR is fast but
        drops small bold header tokens like Q2/Q3/Q4; RapidOCR recovers them,
        so table mode pays ~1 s warm (~2.5 s cold) for a complete grid."""
        import numpy as np
        if self._rapid is None:
            from rapidocr_onnxruntime import RapidOCR
            self._rapid = RapidOCR()
        img = self.image
        w, h = img.width(), img.height()
        arr = np.frombuffer(img.constBits(), dtype=np.uint8,
                            count=w * h * 4).reshape(h, w, 4)
        bgr = np.ascontiguousarray(arr[:, :, :3])
        with self._rapid_lock:
            t0 = time.perf_counter()
            out, _ = self._rapid(bgr)
            ms = (time.perf_counter() - t0) * 1000
        boxes: list[Box] = []
        for item in out or []:
            box, text, _score = item
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            boxes.append((str(text), int(min(xs)), int(min(ys)),
                          int(max(xs) - min(xs)), int(max(ys) - min(ys))))
        return boxes, ms

    def _table_worker(self, job: int) -> None:
        try:
            try:
                boxes, rapid_ms = self._rapid_ocr()
                layout = _boxes_to_rows(boxes)
                self.delivery.emit(job, "layout", layout,
                                   f"RapidOCR {rapid_ms:.0f} ms")
                md = _md_table_from_boxes(boxes)
                if md:
                    ncols = md.splitlines()[0].count("|") - 1
                    nrows = md.count("\n") - 1
                    self.delivery.emit(
                        job, "table_md", md,
                        f"RapidOCR {rapid_ms:.0f} ms · {nrows}×{ncols} 网格")
                    return
            except Exception:
                pass
            # fallback: the fast Windows OCR layout goes through Qwen
            user = ("把下面按视觉行重排的 OCR 文本还原成一张完整 Markdown 表格。"
                    "同一行的单元格用 | 分隔。保留所有数字和单位，列数以内容为准，"
                    "不要解释，只输出表格。\n\n" + self.layout_text[:6000])
            out, ms = self.qwen.chat(QWEN_SYSTEM, user, max_tokens=560)
            self.delivery.emit(job, "qwen", out, f"Qwen {ms:.0f} ms")
        except Exception as exc:
            self.delivery.emit(job, "error", f"{type(exc).__name__}: {exc}", "")

    def _qwen_worker(self, job: int, user: str, max_tokens: int) -> None:
        try:
            out, ms = self.qwen.chat(QWEN_SYSTEM, user, max_tokens=max_tokens)
            self.delivery.emit(job, "qwen", out, f"Qwen2.5-1.5B 本地 · {ms:.0f} ms")
        except Exception as exc:
            self.delivery.emit(job, "error", f"{type(exc).__name__}: {exc}", "")

    def _deliver(self, job: int, kind: str, text: str, meta: str) -> None:
        if job != self._job:
            return
        self._last_kind = kind
        if kind == "layout":
            self.raw.setPlainText(text)
            if meta:
                self.status.setText(meta)
            return
        if kind == "table_md":
            self.result_text = text
            self.btn_copy.setEnabled(True)
            self.result.setMarkdown(text)
            self.status.setText(meta)
            parts = self.meta.text().split("\n")
            self.meta.setText(parts[0] + "\n" + parts[1] + "\n" + meta)
            return
        if kind == "error":
            self.result.setHtml(
                f"<span style='color:{ACCENT_HI}'>{html.escape(text)}</span>")
            self.status.setText("失败")
            return
        self.result_text = text
        self.btn_copy.setEnabled(True)
        if kind == "translate":
            src = html.escape(self.plain_text[:2400]).replace("\n", "<br>")
            dst = html.escape(text).replace("\n", "<br>")
            self.result.setHtml(
                f"<div style='color:{INK_FAINT};font-size:11px;"
                f"letter-spacing:1px'>原文</div>"
                f"<div style='color:{INK_DIM};line-height:150%'>{src}</div>"
                f"<div style='height:14px'></div>"
                f"<div style='color:{ACCENT_HI};font-size:11px;"
                f"letter-spacing:1px'>译文</div>"
                f"<div style='color:{INK};font-size:15px;line-height:155%'>{dst}</div>")
        elif kind == "qwen":
            if self.mode == "table":
                self.result.setMarkdown(text)
            else:
                self.result.setHtml(
                    f"<div style='color:{INK};font-size:14px;"
                    f"line-height:160%'>{html.escape(text).replace(chr(10), '<br>')}</div>")
        self.status.setText(meta)
        self.meta.setText(self.meta.text().split("\n")[0] + "\n" +
                          self.meta.text().split("\n")[1] + "\n" + meta)

    def copy_result(self) -> None:
        if not self.result_text:
            return
        QGuiApplication.clipboard().setText(self.result_text)
        self.btn_copy.setText("已复制")
        QTimer.singleShot(1100, lambda: self.btn_copy.setText("复制结果"))

    def closeEvent(self, event):  # noqa: N802
        if self._quitting:
            event.accept()
            return
        self.hide()
        event.ignore()

    def shutdown(self) -> None:
        self._quitting = True
        try:
            ctypes.windll.user32.UnregisterHotKey(None, 2)
            self.mt.close()
            self.qwen.close()
            self.ocr.close()
        except Exception:
            pass


class HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callback) -> None:
        super().__init__()
        self.callback = callback

    def nativeEventFilter(self, event_type, message):
        try:
            if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY and int(msg.wParam) == 2:
                    self.callback()
        except Exception:
            pass
        return False, 0


class LensApp:
    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.panel = LensPanel()
        self.panel.show()
        self.panel.hide()
        self.tray = None
        self._build_tray()
        app.aboutToQuit.connect(self.panel.shutdown)
        self.app.installNativeEventFilter(HotkeyFilter(self.select))
        self.hotkey_ok = bool(ctypes.windll.user32.RegisterHotKey(
            None, 2, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x4B))

    def _build_tray(self) -> None:
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(WORLD_2))
        p.setPen(QPen(QColor(LINE), 3))
        p.drawEllipse(4, 4, 56, 56)
        p.setPen(QPen(QColor(INK), 4))
        p.drawEllipse(19, 19, 26, 26)
        p.setPen(QPen(QColor(ACCENT), 5, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(32, 9, 32, 18)
        p.drawLine(32, 46, 32, 55)
        p.end()
        self.icon = QIcon(pm)
        self.app.setWindowIcon(self.icon)
        self.tray = QSystemTrayIcon(self.icon)
        menu = QMenu()
        a = QAction("框选理解 (Ctrl+Alt+K)", menu)
        a.triggered.connect(self.select)
        menu.addAction(a)
        b = QAction("显示 / 隐藏面板", menu)
        b.triggered.connect(self.toggle_panel)
        menu.addAction(b)
        menu.addSeparator()
        q = QAction("退出", menu)
        q.triggered.connect(self.app.quit)
        menu.addAction(q)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.select() if reason == QSystemTrayIcon.Trigger else None)
        self.tray.show()

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.panel.hide()
        else:
            self.panel.show()
            self.panel.raise_()
            self.panel.activateWindow()

    def select(self) -> None:
        if self.panel.isVisible():
            self.panel.hide()
        self.panel.start_capture()

    def close(self) -> None:
        if self.tray:
            self.tray.hide()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Lens")
    app.setQuitOnLastWindowClosed(False)
    from app.instance import SingleInstance
    guard = SingleInstance("transE-lab-lens")
    if not guard.try_start():
        return 0
    lens = LensApp(app)
    app.aboutToQuit.connect(lens.close)
    lens.tray.showMessage(
        "Lens 已就绪",
        "Ctrl+Alt+K 框选屏幕；Esc 取消。" if lens.hotkey_ok else
        "Ctrl+Alt+K 被占用，请用托盘菜单框选。",
        QSystemTrayIcon.Information, 2600)
    QTimer.singleShot(300, lens.select)
    print("lens ready; hotkey", lens.hotkey_ok, flush=True)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
