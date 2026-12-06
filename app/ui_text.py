"""文本翻译页：手动输入 / 截图取词，走与实时链路完全相同的引擎与缓存。"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup, QHBoxLayout, QPlainTextEdit, QPushButton, QSplitter,
    QStackedWidget, QVBoxLayout, QWidget,
)

from . import vision, win32
from .glyphs import icon, icon_size
from .ocr import shared_engine
from .snip import SnipOverlay
from .snip_view import SnipPreview
from .ui_kit import INK_DIM, hairline, label, vspace

_TARGET_NAMES = {"zh": "中文", "zh-cn": "中文", "en": "英文", "ja": "日文", "ko": "韩文",
                 "ru": "俄文", "fr": "法文", "de": "德文", "es": "西班牙文"}
_IDLE_HINT = "就绪 · Ctrl+Enter 翻译"


class _Bridge(QObject):
    done = Signal(list, float, str)
    fail = Signal(str)
    snip_text = Signal(str, float, object)


class TextPage(QWidget):
    def __init__(self, service, engine_manager, get_target, parent=None):
        super().__init__(parent)
        self.service = service
        self.mgr = engine_manager
        self.get_target = get_target

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 14)
        root.setSpacing(0)

        # 抬头：左边说这是什么，右边说此刻译成什么语、由谁翻
        head = QHBoxLayout()
        head.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(label("文本翻译", "title"))
        sub = label("每行一段，逐段翻译；与实时覆盖共用同一套引擎与缓存。", "faint")
        sub.setWordWrap(True)
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.target_chip = label("目标 · 中文", "chip")
        self.target_chip.setToolTip("在「实时翻译」页的设置里改目标语")
        chips.addWidget(self.target_chip)
        head.addLayout(chips)
        root.addLayout(head)
        root.addWidget(vspace(12))
        root.addWidget(hairline())
        root.addWidget(vspace(12))

        # 动作条与状态分开：按钮是按钮，读数不跟按钮抢目光
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.snip = QPushButton("截图翻译")
        self.snip.setObjectName("ghost")
        self.snip.setIcon(icon("crop", INK_DIM, 15))
        self.snip.setIconSize(icon_size(15))
        self.snip.setToolTip("框选屏幕区域，OCR 取词后自动翻译（Esc 取消框选）")
        self.go = QPushButton("翻译")
        self.go.setObjectName("primary")
        self.go.setMinimumWidth(108)
        self.go.setToolTip("翻译原文（Ctrl+Enter）")
        bar.addWidget(self.snip)
        bar.addWidget(self.go)
        bar.addStretch(1)
        root.addLayout(bar)
        root.addWidget(vspace(8))
        self.info = label(_IDLE_HINT, "mono")
        self.info.setMinimumHeight(16)
        root.addWidget(self.info)
        root.addWidget(vspace(10))

        self.split = QSplitter(Qt.Vertical)
        self.split.setHandleWidth(10)
        self.split.setChildrenCollapsible(False)

        # ---- 原文卡片 ----
        src_card = QWidget()
        src_card.setObjectName("card")
        sv = QVBoxLayout(src_card)
        sv.setContentsMargins(14, 10, 14, 12)
        sv.setSpacing(6)
        sh = QHBoxLayout()
        sh.setSpacing(8)
        sh.addWidget(label("原文", "rowlabel"))
        self.count = label("空", "mono")
        sh.addWidget(self.count)
        sh.addStretch(1)
        self.clear = QPushButton("清空")
        self.clear.setObjectName("link")
        self.clear.setEnabled(False)
        self.clear.clicked.connect(self._clear)
        sh.addWidget(self.clear)
        sv.addLayout(sh)
        self.src = QPlainTextEdit()
        self.src.setObjectName("flat")
        self.src.setPlaceholderText("粘贴或输入要翻译的文本，每行一段…")
        sv.addWidget(self.src, 1)
        src_card.setMinimumHeight(150)

        # ---- 译文卡片：文本与成图共用一块位置，用分段切 ----
        out_card = QWidget()
        out_card.setObjectName("card")
        ov = QVBoxLayout(out_card)
        ov.setContentsMargins(14, 10, 14, 12)
        ov.setSpacing(6)
        oh = QHBoxLayout()
        oh.setSpacing(4)
        oh.addWidget(label("译文", "rowlabel"))
        oh.addStretch(1)
        self.seg_text = QPushButton("文本")
        self.seg_img = QPushButton("图片")
        for b in (self.seg_text, self.seg_img):
            b.setObjectName("seg")
            b.setCheckable(True)
        self.seg_text.setChecked(True)
        self.seg_img.setEnabled(False)
        self.seg_img.setToolTip("截图翻译后才有成图")
        self.seg = QButtonGroup(self)
        self.seg.setExclusive(True)
        self.seg.addButton(self.seg_text)
        self.seg.addButton(self.seg_img)
        self.seg_text.clicked.connect(self._hide_preview)
        self.seg_img.clicked.connect(self._show_preview)
        oh.addWidget(self.seg_text)
        oh.addWidget(self.seg_img)
        self.copy_text = QPushButton("复制")
        self.copy_text.setObjectName("small")
        self.copy_text.setToolTip("复制译文文本")
        self.copy_text.setEnabled(False)
        self.copy_text.clicked.connect(self._copy_text)
        oh.addSpacing(10)
        oh.addWidget(self.copy_text)
        ov.addLayout(oh)

        self.out = QPlainTextEdit()
        self.out.setObjectName("flat")
        self.out.setReadOnly(True)
        self.out.setPlaceholderText("译文会出现在这里。")
        self.out.textChanged.connect(
            lambda: self.copy_text.setEnabled(bool(self.out.toPlainText())))
        self.preview = SnipPreview()
        self.preview.activated.connect(self._open_viewer)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.out)
        self.stack.addWidget(self.preview)
        ov.addWidget(self.stack, 1)
        out_card.setMinimumHeight(220)

        self.split.addWidget(src_card)
        self.split.addWidget(out_card)
        self.split.setStretchFactor(0, 4)
        self.split.setStretchFactor(1, 6)
        self.split.setSizes([190, 300])
        root.addWidget(self.split, 1)

        self._bridge = _Bridge()
        self._bridge.done.connect(self._on_done)
        self._bridge.fail.connect(self._on_fail)
        self._bridge.snip_text.connect(self._on_snip_text)
        self.go.clicked.connect(self._run)
        self.snip.clicked.connect(self._snip_start)
        self.src.textChanged.connect(self._update_count)
        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(self._run)

        self._overlay: SnipOverlay | None = None
        self._snip_ms = 0.0
        self._snip_ctx: tuple | None = None      # (截图 BGRA, OCR 行块, dpr)
        self._result: tuple | None = None        # (译文成图, 原图, dpr)
        self._ocr_warmed = False
        self._refresh_chips()

    def showEvent(self, event):  # noqa: N802
        """第一次切到本页就后台预热 OCR（建会话约 1 秒），别让第一次框选干等。"""
        super().showEvent(event)
        self._refresh_chips()
        if not self._ocr_warmed:
            self._ocr_warmed = True
            threading.Thread(target=shared_engine, daemon=True).start()
            self.src.setFocus()

    # ---------------- 抬头芯片 / 字数 ----------------
    def _refresh_chips(self) -> None:
        tgt = (self.get_target() or "zh").lower()
        self.target_chip.setText(f"目标 · {_TARGET_NAMES.get(tgt, tgt.upper())}")

    def _update_count(self) -> None:
        text = self.src.toPlainText()
        n = len(text.strip())
        self.count.setText("空" if n == 0 else f"{n} 字符")
        self.clear.setEnabled(bool(text))

    def _copy_text(self) -> None:
        body = self.out.toPlainText()
        if not body:
            return
        QGuiApplication.clipboard().setText(body)
        self._set_info(f"已复制 {len(body)} 字符译文")

    # ---------------- 截图翻译 ----------------
    def _snip_start(self) -> None:
        if self._overlay is not None:
            return
        ov = SnipOverlay()
        self._overlay = ov
        ov.accepted.connect(self._snip_done)
        ov.cancelled.connect(self._snip_cancel)
        self.destroyed.connect(ov.close)
        ov.show()
        ov.raise_()
        ov.activateWindow()
        self.snip.setEnabled(False)
        self._set_info("框选要翻译的区域…（Esc 取消）")

    def _drop_overlay(self) -> None:
        self._overlay = None
        self.snip.setEnabled(True)

    def _snip_cancel(self) -> None:
        self._drop_overlay()
        self._set_info(_IDLE_HINT)

    def _snip_done(self, rect) -> None:
        self._drop_overlay()
        self.snip.setEnabled(False)
        self._set_info("OCR 识别中…")
        bridge = self._bridge

        def work():
            try:
                cap = win32.ScreenCapturer(rect.width(), rect.height())
                arr = cap.grab(rect.x(), rect.y())
                cap.close()
                eng = shared_engine()
                blocks = eng.run(arr[:, :, :3])
                lines = vision.group_lines(blocks)
                text = "\n".join(b.text for b in lines)
                dpr = QGuiApplication.primaryScreen().devicePixelRatio()
                bridge.snip_text.emit(text, eng.last_ms, (arr, lines, dpr))
            except Exception as exc:
                bridge.fail.emit(f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_snip_text(self, text: str, ms: float, ctx=None) -> None:
        self.snip.setEnabled(True)
        if not text.strip():
            self._set_info("截图里没识别到文字。", "warn")
            return
        self.src.setPlainText(text)
        self._snip_ms = ms
        self._snip_ctx = ctx        # (截图 BGRA, OCR 行块)：留给译完后压成图
        self._hide_preview()        # 先回到文本，让取词结果立刻可见
        self._run()

    # ---------------- 译文成图（页内预览） ----------------
    def _show_preview(self) -> None:
        if self._result is None:
            return
        self.stack.setCurrentWidget(self.preview)
        self.seg_text.setChecked(False)
        self.seg_img.setChecked(True)
        self.copy_text.setVisible(False)

    def _hide_preview(self) -> None:
        self.stack.setCurrentWidget(self.out)
        self.seg_text.setChecked(True)
        self.seg_img.setChecked(False)
        self.copy_text.setVisible(True)

    def _toggle_preview(self) -> None:
        if self.stack.currentWidget() is self.preview:
            self._hide_preview()
        else:
            self._show_preview()

    def _open_viewer(self) -> None:
        """双击图 → 1:1 大图窗；已经开着就换图，不叠第二个。"""
        if self._result is None:
            return
        from .snip_view import SnipViewer
        dlg = getattr(self, "_viewer", None)
        try:
            dlg.width()
        except (AttributeError, RuntimeError):
            dlg = None
        if dlg is None:
            dlg = SnipViewer(*self._result, self.window())
            dlg.setAttribute(Qt.WA_DeleteOnClose, True)
            self._viewer = dlg
        else:
            dlg.set_images(*self._result)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _clear(self) -> None:
        self.src.clear()
        self.out.clear()
        self._snip_ms = 0.0
        self._snip_ctx = None
        self._result = None
        self.preview.clear()
        self._hide_preview()
        self.seg_img.setEnabled(False)
        self.seg_img.setToolTip("截图翻译后才有成图")
        self._set_info(_IDLE_HINT)
        self._update_count()

    def _set_info(self, text: str, kind: str = "mono") -> None:
        self.info.setObjectName(kind)
        self.info.setText(text)
        self.info.style().unpolish(self.info)
        self.info.style().polish(self.info)

    def _run(self) -> None:
        if not self.go.isEnabled():
            return
        lines = [l.strip() for l in self.src.toPlainText().splitlines() if l.strip()]
        if not lines:
            self._set_info("先输入要翻译的文本。")
            return
        self.go.setEnabled(False)
        self.snip.setEnabled(False)     # 一次只跑一件事，别在翻译途中又去框选
        self._set_info("翻译中…")
        if self.service.primary is None and getattr(self.mgr, "busy", False):
            self._set_info("翻译模型加载中…（首次约几秒）")
        if self._snip_ctx is None and self._result is not None:
            # 手动翻译（不是刚框选的那一次）：旧成图已经对不上新译文了，收掉
            self._result = None
            self.preview.clear()
            self._hide_preview()
            self.seg_img.setEnabled(False)
        target = self.get_target()
        svc = self.service
        bridge = self._bridge
        self._run_lines = lines

        def work():
            import time
            t0 = time.perf_counter()
            try:
                # 主引擎还在后台加载时等它，别掉进词典兜底把原文逐词硬换
                if svc.primary is None and self.mgr is not None:
                    deadline = time.time() + 15
                    while svc.primary is None and time.time() < deadline:
                        eng = getattr(self.mgr, "engine", None)
                        if eng is not None:
                            svc.primary = eng
                            break
                        if not getattr(self.mgr, "busy", False):
                            break
                        time.sleep(0.05)
                res = svc.translate(lines, target)
                bridge.done.emit(res, (time.perf_counter() - t0) * 1000, svc.last_engine)
            except Exception as exc:
                bridge.fail.emit(f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_done(self, res: list, ms: float, engine: str) -> None:
        self.out.setPlainText("\n".join(res))
        extra = f" · OCR {self._snip_ms:.0f}ms" if self._snip_ms else ""
        self._snip_ms = 0.0
        eng = engine.replace("local:", "").replace("glossary+", "")
        self._set_info(f"{len(res)} 段 · 翻译 {ms:.0f}ms · {eng}{extra}")
        self.go.setEnabled(True)
        self.snip.setEnabled(True)
        self._refresh_chips()
        self._compose_result(res)

    def _compose_result(self, res: list) -> None:
        """截图来源且行数对得上时，把译文画回原图并弹出查看。"""
        ctx = self._snip_ctx
        self._snip_ctx = None
        if ctx is None:
            return
        arr, blocks, dpr = ctx
        if len(res) != len(blocks) or len(blocks) == 0:
            return
        if getattr(self, "_run_lines", None) != [b.text for b in blocks]:
            return      # 期间被手改过，映射不可靠，宁可不压图
        from .overlay import bgra_to_qimage
        from .snip_view import build_items, render
        try:
            trans = render(arr, build_items(arr, blocks, res))
        except Exception as exc:
            self._set_info(f"成图失败：{type(exc).__name__}: {exc}", "warn")
            return
        self._result = (trans, bgra_to_qimage(arr).copy(), dpr)
        self.seg_img.setEnabled(True)
        self.seg_img.setToolTip("查看画在截图上的译文图")
        self.preview.set_images(*self._result)
        self._show_preview()

    def _on_fail(self, msg: str) -> None:
        self.snip.setEnabled(True)
        self._snip_ctx = None
        self._set_info(msg, "warn")
        self.go.setEnabled(True)
