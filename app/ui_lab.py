"""实验功能页：只在验证中的能力留在这里，逐项显式开关。

③ VLM 精读车道。
① 翻译膜 / ② 事件驱动通道 / ④ 语境监督环已转正式版，入口在「实时翻译」页；
⑤ 学习模式升级为独立的「查词」模块（app/ui_study.py）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QRect, QPoint, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QHBoxLayout,
                               QListWidget, QListWidgetItem, QPushButton,
                               QPlainTextEdit, QVBoxLayout, QWidget)

from . import win32
from .learning import VocabBook
from .uia_text import dpi_scale
from .ui_kit import Notice, Section, eyebrow, hairline, label, vspace


class SnipOverlay(QWidget):
    """全屏框选：拖拽选区，松开返回逻辑坐标 QRect。Esc 取消。"""

    picked = Signal(object)
    cancelled = Signal()

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setGeometry(QGuiApplication.primaryScreen().virtualGeometry())
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._origin = QPoint()
        self._rect = QRect()
        self._drag = False

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 90))
        if not self._rect.isNull():
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            p.fillRect(self._rect, Qt.GlobalColor.transparent)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            p.setPen(QPen(QColor(45, 108, 223), 2))
            p.drawRect(self._rect)
        p.setPen(QPen(QColor(255, 255, 255)))
        p.setFont(QFont("Microsoft YaHei UI", 12))
        p.drawText(20, 30, "拖拽框选要精读的区域 · Esc 取消")
        p.end()

    def mousePressEvent(self, e):
        self._origin = e.position().toPoint()
        self._rect = QRect(self._origin, self._origin)
        self._drag = True
        self.update()

    def mouseMoveEvent(self, e):
        if self._drag:
            self._rect = QRect(self._origin, e.position().toPoint()).normalized()
            self.update()

    def mouseReleaseEvent(self, e):
        self._drag = False
        # 回报全局坐标：覆盖层铺满虚拟桌面时原点可能为负，局部坐标会抓错地方
        r = self._rect.translated(self.geometry().topLeft())
        self.hide()
        if r.width() > 8 and r.height() > 8:
            self.picked.emit(r)
        else:
            self.cancelled.emit()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.hide()
            self.cancelled.emit()


class VocabDialog(QDialog):
    def __init__(self, vocab: VocabBook, parent=None):
        super().__init__(parent)
        self.vocab = vocab
        self.setWindowTitle(f"生词本 · {len(vocab)} 词")
        self.resize(420, 480)
        lay = QVBoxLayout(self)
        self.list = QListWidget()
        self._fill()
        row = QHBoxLayout()
        self.btn_del = QPushButton("删除选中")
        self.btn_export = QPushButton("导出 Markdown")
        self.btn_close = QPushButton("关闭")
        row.addWidget(self.btn_del)
        row.addWidget(self.btn_export)
        row.addWidget(self.btn_close)
        lay.addWidget(self.list)
        lay.addLayout(row)
        self.btn_del.clicked.connect(self._del)
        self.btn_export.clicked.connect(self._export)
        self.btn_close.clicked.connect(self.accept)

    def _fill(self):
        self.list.clear()
        for it in self.vocab.all():
            item = QListWidgetItem(f"{it['word']}  —  {it['meaning'] or '（待补）'}")
            item.setData(Qt.ItemDataRole.UserRole, it["word"])
            self.list.addItem(item)

    def _del(self):
        item = self.list.currentItem()
        if item:
            self.vocab.remove(item.data(Qt.ItemDataRole.UserRole))
            self._fill()
            self.setWindowTitle(f"生词本 · {len(self.vocab)} 词")

    def _export(self):
        from pathlib import Path
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getSaveFileName(self, "导出生词本", "vocab.md", "Markdown (*.md)")
        if path:
            self.vocab.export_md(Path(path))


class LabPage(QWidget):
    vlm_log = Signal(str)       # worker → GUI：状态行
    vlm_result = Signal(str)    # worker → GUI：精读结果

    def __init__(self, cfg, save_cb, service, target_get,
                 vlm_getter, snip_hide, snip_restore):
        super().__init__()
        self.cfg = cfg
        self.save_cb = save_cb
        self.service = service
        self.target_get = target_get
        self.vlm_getter = vlm_getter
        self.snip_hide = snip_hide
        self.snip_restore = snip_restore
        self._snip = None
        self._build()
        self._wire()
        self._sync()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(0)

        # —— 抬头 ——
        head = QVBoxLayout()
        head.setSpacing(3)
        head.addWidget(eyebrow("实验功能", "LAB"))
        head.addWidget(label("实验功能", "display"))
        sub = label("这些功能可能不稳定；失败只影响这一项，不动主链路。", "note")
        sub.setWordWrap(True)
        head.addWidget(sub)
        root.addLayout(head)
        root.addWidget(vspace(12))
        root.addWidget(hairline())
        root.addWidget(vspace(12))

        # 已经转正的几条不必再当实验品展示，一句说清去向
        gone = Notice("多数实验已转正。",
                      "翻译膜、事件通道、语境监督环在「实时翻译」页可用；学习模式并入「查词」页。"
                      "这里只剩 VLM 精读。")
        root.addWidget(gone)
        root.addWidget(vspace(18))

        # —— VLM 精读：一行说明 + 一行参数 + 输出 ——
        s1 = Section("01", "VLM 精读", "PADDLEOCR-VL")
        self.vlm_check = QCheckBox("启用：框选区域用视觉模型精读，补传统 OCR 的洞")
        self.vlm_check.setToolTip("适合稀疏文字、图表、手写；纯文字区域用它比 OCR 慢")
        s1.add(self.vlm_check)

        s1.gap(9)
        row3 = QHBoxLayout()
        row3.setSpacing(8)
        row3.addWidget(label("模式", "rowlabel"))
        self.vlm_mode = QComboBox()
        self.vlm_mode.addItems(["文字", "表格"])
        self.vlm_mode.setFixedWidth(96)
        row3.addWidget(self.vlm_mode)
        self.vlm_snip = QPushButton("框选精读")
        self.vlm_snip.setObjectName("ghost")
        row3.addWidget(self.vlm_snip)
        row3.addStretch(1)
        s1.add_layout(row3)

        s1.gap(10)
        self.vlm_out = QPlainTextEdit()
        self.vlm_out.setObjectName("flat")
        self.vlm_out.setReadOnly(True)
        self.vlm_out.setPlaceholderText("精读结果（识别原文 + 译文）显示在这里")
        self.vlm_out.setMinimumHeight(120)
        s1.add(self.vlm_out, 1)
        root.addWidget(s1, 1)

        root.addWidget(vspace(10))
        self.log = label("就绪", "mono")
        self.log.setWordWrap(True)
        root.addWidget(self.log)

    def _wire(self):
        self.vlm_check.toggled.connect(self._on_vlm)
        self.vlm_snip.clicked.connect(self._start_snip)
        self.vlm_log.connect(self.log.setText)
        self.vlm_result.connect(self.vlm_out.setPlainText)

    def _sync(self):
        self.vlm_check.setChecked(bool(self.cfg.get("vlm_enabled", False)))

    def _save(self, key, val):
        self.cfg[key] = val
        self.save_cb(self.cfg)

    # ---- ③ VLM ----
    def _on_vlm(self, on):
        self._save("vlm_enabled", bool(on))
        if on:
            from .vl_ocr import available
            if not available():
                self.log.setText("VLM 模型未就位：到「模型」页下载 PaddleOCR-VL，或保留 lab/v2/models 副本。")
                self.vlm_check.setChecked(False)
                self._save("vlm_enabled", False)
                return
            self.log.setText("VLM 精读已就绪，点「框选精读」选区。首次加载约 2.5s。")

    def _start_snip(self):
        if not self.vlm_check.isChecked():
            self.vlm_check.setChecked(True)
        self.snip_hide()
        self._snip = SnipOverlay()
        self._snip.picked.connect(self._on_snip)
        self._snip.cancelled.connect(lambda: self.snip_restore(True))
        self._snip.show()
        self._snip.activateWindow()
        self._snip.setFocus()

    def _on_snip(self, logical_rect):
        self.snip_restore(True)
        import threading
        # 控件只能在 GUI 线程读：模式在起线程前定好，worker 只拿字符串。
        mode = "table" if self.vlm_mode.currentIndex() == 1 else "ocr"
        # 缩放同理必须在 GUI 线程按"选区落在哪块屏"取：副屏 150% + 主屏 100%
        # 时用主屏标量换算，副屏上的选区会截到主屏的错误位置（截出来一片
        # 桌面或空白）。QGuiApplication 也不是线程安全的，别在 worker 里问。
        dpr = self._dpr_at(logical_rect)
        threading.Thread(target=self._run_vlm, args=(logical_rect, mode, dpr),
                         daemon=True).start()

    @staticmethod
    def _dpr_at(rect) -> float:
        """选区中心所在屏的缩放；拿不到屏就退回主屏，最后兜底 1.0。"""
        from PySide6.QtGui import QGuiApplication
        try:
            center = rect.center()
            # QRectF.center() 是 QPointF，QRect.center() 是 QPoint：
            # 直接 .toPoint() 只在后者上不存在，别让异常把整条路径带到主屏
            pt = center.toPoint() if hasattr(center, "toPoint") else center
            scr = QGuiApplication.screenAt(pt)
        except Exception:
            scr = None
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        return float(scr.devicePixelRatio() or 1.0) if scr is not None else 1.0

    def _run_vlm(self, lr, mode, dpr: float | None = None):
        try:
            # dpr 由 GUI 线程算好传进来；直接调用（测试/脚本）时才自己取一次
            d = dpr if dpr else dpi_scale()
            x, y = int(lr.left() * d), int(lr.top() * d)
            w, h = int(lr.width() * d), int(lr.height() * d)
            cap = win32.ScreenCapturer(w, h)
            try:
                frame = cap.grab(x, y)
            finally:
                cap.close()
            engine = self.vlm_getter()
            self.vlm_log.emit("VLM 精读中…")
            raw = engine.recognize_bgra(frame, mode)
            lines = [s.strip() for s in raw.replace("|", "\n").splitlines() if s.strip()]
            trans = self.service.translate(lines, self.target_get()) if lines else []
            pairs = "\n".join(f"{a}  →  {b}" for a, b in zip(lines, trans))
            out = f"【识别原文 · {engine.last_ms:.0f}ms】\n{raw}\n\n【译文】\n{pairs}"
            self.vlm_result.emit(out)
            self.vlm_log.emit(f"VLM 精读完成 · {engine.last_ms:.0f}ms · {len(lines)} 行")
        except Exception as exc:
            self.vlm_log.emit(f"VLM 精读失败：{exc}")