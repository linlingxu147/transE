"""文本翻译页：手动输入，走与实时链路完全相同的引擎与缓存。

框选翻译已由 Lens（app/lens.py）接管：本页按钮只负责发请求，主窗在
框选期间隐藏/恢复仍由 ControlPanel 统一处理。
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout, QPlainTextEdit, QPushButton, QSizePolicy, QSplitter,
    QVBoxLayout, QWidget,
)

from .glyphs import icon, icon_size
from .translate import translate_with_stats
from .ui_kit import INK_DIM, Section, eyebrow, hairline, label, vspace

_TARGET_NAMES = {"zh": "中文", "zh-cn": "中文", "en": "英文", "ja": "日文",
                 "ko": "韩文", "ru": "俄文", "fr": "法文", "de": "德文",
                 "es": "西班牙文"}
_IDLE_HINT = "就绪 · Ctrl+Enter 翻译"


class _Bridge(QObject):
    done = Signal(int, list, float, str, bool, str)  # token, 译文, 耗时, 引擎, 降级, 错误
    fail = Signal(int, str)


class TextPage(QWidget):
    request_lens = Signal()

    def __init__(self, service, engine_manager, get_target, parent=None):
        super().__init__(parent)
        self.service = service
        self.mgr = engine_manager
        self.get_target = get_target

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 14)
        root.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(eyebrow("文本翻译", "TEXT"))
        titles.addWidget(label("文本翻译", "display"))
        sub = label("每行一段，逐段翻译；与实时覆盖共用同一套引擎与缓存。", "faint")
        sub.setWordWrap(True)
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.target_chip = label("目标 · 中文", "chip")
        self.target_chip.setToolTip("在「实时翻译」页的设置里改目标语")
        self.target_chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        chips.addWidget(self.target_chip, 0, Qt.AlignmentFlag.AlignTop)
        head.addLayout(chips)
        root.addLayout(head)
        root.addWidget(vspace(12))
        root.addWidget(hairline())
        root.addWidget(vspace(12))

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.lens_btn = QPushButton("框选翻译")
        self.lens_btn.setObjectName("ghost")
        self.lens_btn.setIcon(icon("crop", INK_DIM, 15))
        self.lens_btn.setIconSize(icon_size(15))
        self.lens_btn.setToolTip(
            "框选任意屏幕区域：翻译 / 原位翻译 / 提取表格（Ctrl+Alt+Q；Esc 取消）")
        self.go = QPushButton("翻译")
        self.go.setObjectName("primary")
        self.go.setMinimumWidth(108)
        self.go.setToolTip("翻译原文（Ctrl+Enter）")
        bar.addWidget(self.lens_btn)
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

        src_card = Section("01", "原文", "SOURCE")
        self.count = label("空", "mono")
        src_card.head.addWidget(self.count)
        src_card.head.addSpacing(4)
        self.clear = QPushButton("清空")
        self.clear.setObjectName("link")
        self.clear.setEnabled(False)
        self.clear.clicked.connect(self._clear)
        src_card.head.addWidget(self.clear)
        self.src = QPlainTextEdit()
        self.src.setObjectName("flat")
        self.src.setPlaceholderText("粘贴或输入要翻译的文本，每行一段…")
        src_card.add(self.src, 1)
        src_card.setMinimumHeight(130)

        out_card = Section("02", "译文", "OUTPUT")
        self.copy_text = QPushButton("复制")
        self.copy_text.setObjectName("small")
        self.copy_text.setToolTip("复制译文文本")
        self.copy_text.setEnabled(False)
        self.copy_text.clicked.connect(self._copy_text)
        out_card.head.addWidget(self.copy_text)
        self.out = QPlainTextEdit()
        self.out.setObjectName("flat")
        self.out.setReadOnly(True)
        self.out.setPlaceholderText("译文会出现在这里。")
        self.out.textChanged.connect(
            lambda: self.copy_text.setEnabled(bool(self.out.toPlainText())))
        out_card.add(self.out, 1)
        out_card.setMinimumHeight(120)

        self.split.addWidget(src_card)
        self.split.addWidget(out_card)
        self.split.setStretchFactor(0, 4)
        self.split.setStretchFactor(1, 6)
        self.split.setSizes([190, 300])
        root.addWidget(self.split, 1)

        self._bridge = _Bridge()
        self._bridge.done.connect(self._on_done)
        self._bridge.fail.connect(self._on_fail)
        self.go.clicked.connect(self._run)
        self.lens_btn.clicked.connect(self.request_lens.emit)
        self.src.textChanged.connect(self._update_count)
        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(self._run)

        self._run_token = 0
        self._run_finished = True
        self._refresh_chips()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._refresh_chips()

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

    def _clear(self) -> None:
        self.src.clear()
        self.out.clear()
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
        lines = [line.strip() for line in self.src.toPlainText().splitlines()
                 if line.strip()]
        if not lines:
            self._set_info("先输入要翻译的文本。")
            return
        self.go.setEnabled(False)
        self.lens_btn.setEnabled(False)
        self._set_info("翻译中…")

        self._run_token += 1
        token = self._run_token
        self._run_finished = False
        # 会话式懒加载：第一次真正翻译时才触发当前选中引擎的加载
        if self.mgr is not None and hasattr(self.mgr, "ensure_started"):
            try:
                self.mgr.ensure_started()
            except Exception:
                pass
        if self.service.primary is None and getattr(self.mgr, "busy", False):
            self._set_info("翻译模型加载中…（首次约几秒）")

        target = self.get_target()
        svc = self.service
        bridge = self._bridge

        def work():
            import time
            t0 = time.perf_counter()
            try:
                if svc.primary is None and self.mgr is not None:
                    # 只等工作线程/GUI 线程把引擎挂上 svc.primary，绝不在工作
                    # 线程里写 svc.primary（服务状态归 GUI 线程）。
                    deadline = time.time() + 120
                    while svc.primary is None and time.time() < deadline:
                        if (not getattr(self.mgr, "busy", False)
                                and getattr(self.mgr, "engine", None) is None):
                            break
                        time.sleep(0.05)
                    if svc.primary is None and not self._dict_only():
                        bridge.fail.emit(
                            token,
                            "本地翻译模型还没就绪（首次加载较慢，或上次加载失败）。"
                            "到「模型」页确认引擎状态后再试一次。")
                        return
                res, info = translate_with_stats(svc, lines, target)
                bridge.done.emit(token, res, (time.perf_counter() - t0) * 1000,
                                 info.get("engine", "-"),
                                 bool(info.get("degraded", False)),
                                 str(info.get("error", "") or ""))
            except Exception as exc:
                bridge.fail.emit(token, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _dict_only(self) -> bool:
        spec = getattr(self.mgr, "spec", None)
        return bool(getattr(spec, "builtin", False))

    def _on_done(self, token: int, res: list, ms: float, engine: str,
                 degraded: bool = False, err: str = "") -> None:
        if token != self._run_token:
            return
        self._run_finished = True
        self.out.setPlainText("\n".join(res))
        eng = str(engine or "-").replace("local:", "").replace("glossary+", "词表+")
        if eng == "cache":
            eng = "缓存"
        base = f"{len(res)} 段 · 翻译 {ms:.0f}ms · {eng}"
        if err:
            self._set_info(
                f"{base} · 本地引擎出错，部分行保留原文：{err[:60]}", "warn")
        elif degraded:
            self._set_info(f"{base} · 部分行没译出来，已保留原文", "warn")
        else:
            self._set_info(base)
        self.go.setEnabled(True)
        self.lens_btn.setEnabled(True)
        self._refresh_chips()

    def _on_fail(self, token: int, msg: str) -> None:
        if token != self._run_token:
            return
        self._run_finished = True
        self._set_info(msg, "warn")
        self.go.setEnabled(True)
        self.lens_btn.setEnabled(True)
