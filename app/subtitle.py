"""底部浮动字幕条：置顶、不抢焦点、抓屏不可见。

和覆盖层同一条理由——它若被截进屏幕，OCR 会把自己刚贴的译文当成原文，
于是判脏、重翻、再贴，形成闭环。所以显示时立刻对抓屏 API 隐身。
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetricsF, QGuiApplication, QPainter
from PySide6.QtWidgets import QWidget

from . import win32
from .ui_kit import ACCENT, INK, INK_DIM, INK_FAINT, SLIP_LINE

WIDTH = 880          # 最宽 880：再宽就压到游戏小地图了
PAD_X = 16
PAD_Y = 10
GAP = 5
LINE_H = 30          # 译文行高 20/30
MAX_TGT_LINES = 2
BOTTOM = 64          # 距底 64
HIDE_AFTER_MS = 9000


class SubtitleBar(QWidget):
    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)

        self._src = ""
        self._tgt = ""
        self._note = ""
        self._listening = False
        self._protected = False
        self._partial = False      # True = 流式预览（原文灰字，尚无译文）

        self._f_src = QFont("Microsoft YaHei UI")
        self._f_src.setPixelSize(11)
        self._f_tgt = QFont("Microsoft YaHei UI")
        self._f_tgt.setPixelSize(20)
        self._f_note = QFont("Consolas")
        self._f_note.setPixelSize(10)

        self._hide_t = QTimer(self)
        self._hide_t.setSingleShot(True)
        self._hide_t.timeout.connect(self.hide)

    # ---------------- 状态 ----------------
    def set_listening(self, on: bool) -> None:
        self._listening = on
        if on:
            self.show_bar()
        self.update()

    def set_text(self, src: str, tgt: str, note: str = "") -> None:
        self._src = (src or "").strip()
        self._tgt = (tgt or "").strip()
        self._note = note or ""
        self._partial = False
        self._relayout()
        self.show_bar()

    def set_partial(self, src: str, note: str = "") -> None:
        """流式预览：当前听到的原文先以弱化灰字上屏，译文等收句定稿再补。

        只替换原文行和提示，不动上一条已成句的译文；空文本忽略。
        """
        t = (src or "").strip()
        if not t:
            return
        self._src = t
        self._tgt = ""
        self._note = note or ""
        self._partial = True
        self._relayout()
        self.show_bar()

    def clear_partial(self) -> None:
        if self._partial:
            self._src = ""
            self._note = ""
            self._partial = False
            self._relayout()
            self.update()

    def show_bar(self) -> None:
        self._relayout()
        self.show()
        self.raise_()
        self._hide_t.start(HIDE_AFTER_MS)

    def clear(self) -> None:
        self._src = self._tgt = self._note = ""
        self._listening = False
        self._partial = False
        self.hide()

    # ---------------- 几何 ----------------
    def _wrap_h(self, font: QFont, text: str, width: float) -> float:
        if not text:
            return 0.0
        fm = QFontMetricsF(font)
        br = fm.boundingRect(QRectF(0, 0, width, 4000),
                             int(Qt.TextWordWrap | Qt.AlignLeft), text)
        return br.height()

    def _relayout(self) -> None:
        inner = WIDTH - 2 * PAD_X
        h_src = self._wrap_h(self._f_src, self._src, inner)
        # 译文最多两行：多出来的不撑高字幕条，否则会盖住半个画面
        h_tgt = min(self._wrap_h(self._f_tgt, self._tgt, inner),
                    MAX_TGT_LINES * LINE_H) if self._tgt else 0.0
        h_note = self._wrap_h(self._f_note, self._note, inner) if self._note else 0.0
        height = int(PAD_Y * 2 + h_src + (GAP + h_tgt if h_tgt else 0)
                     + (GAP + h_note if h_note else 0)) + 2
        height = max(56, min(height, 220))
        self.setFixedSize(WIDTH, height)
        scr = (QGuiApplication.screenAt(QCursor.pos()) or
               QGuiApplication.primaryScreen())
        if scr is not None:
            g = scr.availableGeometry()
            x = g.x() + (g.width() - WIDTH) // 2
            y = g.y() + g.height() - height - BOTTOM
            self.move(x, y)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if not self._protected:
            try:
                win32.exclude_from_capture(int(self.winId()))
                self._protected = True
            except Exception:
                pass

    # ---------------- 绘制 ----------------
    def paintEvent(self, _event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        # 字幕条是贴条系统的例外：贴底、横跨画面，用冷炭 88% 读作「字幕带」，
        # 不做成可拖动的纸条，所以只有它是冷底 + 暖边。
        p.setPen(QColor(SLIP_LINE))
        p.setBrush(QColor(13, 15, 19, 224))
        p.drawRoundedRect(r, 10, 10)

        if self._listening:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ACCENT))
            p.drawEllipse(QRectF(9, 13, 6, 6))

        x = PAD_X + (12 if self._listening else 0)
        w = self.width() - x - PAD_X
        y = PAD_Y
        if self._src:
            p.setFont(self._f_src)
            # 流式预览用更淡的灰：让用户一眼看出「还在识别，可能会变」
            p.setPen(QColor(INK_FAINT if self._partial else INK_DIM))
            h = self._wrap_h(self._f_src, self._src, w)
            p.drawText(QRectF(x, y, w, h), int(Qt.AlignLeft | Qt.TextWordWrap), self._src)
            y += h + GAP
        if self._tgt:
            p.setFont(self._f_tgt)
            p.setPen(QColor(INK))
            h = min(self._wrap_h(self._f_tgt, self._tgt, w), MAX_TGT_LINES * LINE_H)
            p.drawText(QRectF(x, y, w, h), int(Qt.AlignLeft | Qt.TextWordWrap), self._tgt)
            y += h + GAP
        if self._note:
            p.setFont(self._f_note)
            p.setPen(QColor(INK_FAINT))
            p.drawText(QRectF(x, y, w, 16), int(Qt.AlignLeft | Qt.AlignVCenter), self._note)
        p.end()