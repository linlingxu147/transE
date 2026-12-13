"""查词 / 学习模块（P0）。

一个输入框 + 一张卡片 + 一本生词本。三件事都刻意做窄：
  * 输入：单词查词典、短语查短语表、整句走翻译引擎，且明确标注来源；
  * 卡片：音标、词性、核心义、词形、标签，SAPI 离线发音；
  * 生词本：只收藏与回看，不排复习计划（按用户要求砍掉 SRS）。
屏幕点词（膜常驻行间注）也在这里开关，产出的词进同一张卡、同一本生词本。
"""
from __future__ import annotations

import csv
import threading
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QCompleter, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from .learning import save_meaning
from .lexicon import POS_ZH, Lexicon
from .speech import speaker
from .ui_kit import (ACCENT, INK, INK_DIM, INK_FAINT, LINE, LINE_SOFT,
                     SLIP_2, SLIP_LINE_SOFT, WELL, WORLD_2, Section, eyebrow,
                     hairline, label, vspace)

MAX_SENSES = 4
MAX_CHARS = 150
LIST_CAP = 200          # 生词本列表最多渲染这么多条（导出仍是全量）
VOCAB_MIN = 132         # 生词本列表保底高度：结果卡再长也不许把它挤没


def _clip(text: str, n: int = MAX_CHARS) -> str:
    return text if len(text) <= n else text[:n].rstrip() + "…"


class WordCardView(QFrame):
    """一张词卡：单词 / 音标 / 词性 / 释义 / 词形 / 标签 / 收藏。"""

    add_requested = Signal(object)          # entry dict
    remove_requested = Signal(str)          # word：已在生词本时点按钮 = 移出
    speak_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("wordcard")
        self.setStyleSheet(
            "#wordcard{background:#171A20;border:1px solid %s;border-radius:12px;}" % LINE)
        self._entry: dict | None = None
        self._fallback: tuple[str, str] | None = None
        self._expanded = False
        self._in_vocab = False

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.word_lab = QLabel("")
        self.word_lab.setFont(QFont("Segoe UI", 22, QFont.Weight.DemiBold))
        self.word_lab.setStyleSheet(f"color:{INK};")
        head.addWidget(self.word_lab)
        self.phon_lab = QLabel("")
        self.phon_lab.setStyleSheet(f"color:{INK_DIM};font-size:13px;")
        head.addWidget(self.phon_lab)
        self.play_btn = QPushButton("发音")
        self.play_btn.setObjectName("link")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.clicked.connect(self._speak)
        head.addWidget(self.play_btn)
        head.addStretch(1)
        self.add_btn = QPushButton("＋ 生词本")
        self.add_btn.setObjectName("ghost")
        self.add_btn.clicked.connect(self._add)
        head.addWidget(self.add_btn)
        root.addLayout(head)
        # 初始即空态：词头与两个动作按钮都不该露出来（空卡上挂「发音」
        # 点了没词可读，挂「＋ 生词本」点了没词可收）
        self.word_lab.hide()
        self.phon_lab.hide()
        self.play_btn.hide()
        self.add_btn.hide()

        self.note_lab = QLabel("")
        self.note_lab.setWordWrap(True)
        self.note_lab.setStyleSheet(f"color:{INK_FAINT};font-size:12px;")
        self.note_lab.hide()
        root.addWidget(self.note_lab)

        # chip 行套一层可隐藏容器：没有 chip 时整行藏掉。
        # 空 QHBoxLayout 高度为 0 但上下 spacing 照算，白吃 16px。
        self.pos_wrap = QWidget()
        self.pos_row = QHBoxLayout(self.pos_wrap)
        self.pos_row.setContentsMargins(0, 0, 0, 0)
        self.pos_row.setSpacing(6)
        self.pos_row.addStretch(1)
        self.pos_wrap.hide()
        root.addWidget(self.pos_wrap)

        # 本句语境：译文/模型给的一条建议，放义项上方，不删任何词典义项
        self.rank_lab = QLabel("")
        self.rank_lab.setWordWrap(True)
        self.rank_lab.setStyleSheet(
            f"color:{ACCENT};background:#2B1A17;border-radius:8px;"
            "padding:4px 9px;font-size:12px;")
        self.rank_lab.hide()
        root.addWidget(self.rank_lab)

        self.sense_box = QVBoxLayout()
        self.sense_box.setSpacing(5)
        root.addLayout(self.sense_box)

        # 「展开其余 N 条」必须紧贴义项列表：中间隔着英文释义的话，
        # 一点展开按钮就被新义项推走，鼠标连点第二下会落空。
        self.more_btn = QPushButton("")
        self.more_btn.setObjectName("link")
        self.more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_btn.clicked.connect(self._toggle_more)
        self.more_btn.hide()
        root.addWidget(self.more_btn, 0, Qt.AlignmentFlag.AlignLeft)

        # 英文释义（ECDICT definition）：中文义项之外的补充，弱化显示
        self.def_lab = QLabel("")
        self.def_lab.setWordWrap(True)
        self.def_lab.setStyleSheet(f"color:{INK_FAINT};font-size:12px;")
        self.def_lab.hide()
        root.addWidget(self.def_lab)

        self.form_lab = QLabel("")
        self.form_lab.setWordWrap(True)
        self.form_lab.setStyleSheet(f"color:{INK_DIM};font-size:12px;")
        self.form_lab.hide()
        root.addWidget(self.form_lab)

        self.tag_wrap = QWidget()
        self.tag_row = QHBoxLayout(self.tag_wrap)
        self.tag_row.setContentsMargins(0, 0, 0, 0)
        self.tag_row.setSpacing(6)
        self.tag_row.addStretch(1)
        self.tag_wrap.hide()
        root.addWidget(self.tag_wrap)

        # 空态：一句居中的下一步引导，而不是一行缩在左上角的灰字
        self.hint_lab = QLabel("输入单词或短语开始查词")
        self.hint_lab.setWordWrap(True)
        self.hint_lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_lab.setMinimumHeight(64)
        self.hint_lab.setStyleSheet(f"color:{INK_FAINT};")
        root.addWidget(self.hint_lab)

    # ---- 渲染 ----
    def clear(self):
        self._entry = None
        self._fallback = None
        self._in_vocab = False
        self.word_lab.setText("")
        self.word_lab.hide()
        self.phon_lab.setText("")
        self.phon_lab.hide()
        self.note_lab.hide()
        self.form_lab.hide()
        self.more_btn.hide()
        self.def_lab.hide()
        self.def_lab.setText("")
        self.rank_lab.hide()
        self.rank_lab.setText("")
        self.rank_lab.setToolTip("")
        # 两个 chip 行保留了尾部 stretch，只清控件；释义区整体清空
        for lay in (self.pos_row, self.tag_row):
            while lay.count() > 1:
                it = lay.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.deleteLater()
        self.pos_wrap.hide()
        self.tag_wrap.hide()
        while self.sense_box.count():
            it = self.sense_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self.hint_lab.setText("输入单词或短语开始查词")
        self.hint_lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_lab.setMinimumHeight(64)
        self.hint_lab.setStyleSheet(f"color:{INK_FAINT};")
        self.hint_lab.show()
        # 空态/错误态不该留着上一张词卡的按钮：「发音」点了读的是上一条词，
        # 「生词本」还可能写着"已在生词本"却点不动。
        self.play_btn.hide()
        self.add_btn.hide()

    def show_entry(self, entry: dict, in_vocab: bool = False,
                   rank_gloss: str = "", rank_note: str = "",
                   pending: bool = False):
        self.clear()
        self._entry = entry
        self._expanded = False
        if rank_gloss:
            self.rank_lab.setText(f"本句语境：{rank_gloss}")
            self.rank_lab.setToolTip(rank_note or "")
            self.rank_lab.setStyleSheet(
                f"color:{ACCENT};background:#2B1A17;border-radius:8px;"
                "padding:4px 9px;font-size:12px;")
            self.rank_lab.show()
        elif pending:
            self.rank_lab.setText("正在按本句语境判断词义…")
            self.rank_lab.setStyleSheet(
                f"color:{INK_FAINT};background:#1E2128;border-radius:8px;"
                "padding:4px 9px;font-size:12px;")
            self.rank_lab.show()
        self.hint_lab.hide()
        self.word_lab.setText(entry["word"])
        self.word_lab.show()
        self.phon_lab.setText(f"/{entry['phonetic']}/" if entry.get("phonetic") else "")
        self.phon_lab.show()
        self.play_btn.setVisible(bool(entry.get("phonetic")))
        self.set_saved(in_vocab)

        notes = []
        q = entry.get("query", "")
        if entry.get("lemma_note"):
            notes.append(f"「{q}」是{entry['lemma_note']}")
        elif entry.get("found_form") and q.lower() != entry["word"].lower():
            notes.append(f"「{q}」是 {entry['word']} 的{entry['found_form']}")
        elif q and q.lower() != entry["word"].lower():
            notes.append(f"由「{q}」还原")
        if notes:
            self.note_lab.setText(" · ".join(notes))
            self.note_lab.show()
        else:
            self.note_lab.setText("")
            self.note_lab.hide()

        for k, v in (entry.get("pos") or [])[:4]:
            zh = POS_ZH.get(k, k)
            chip = QLabel(f"{zh}" + (f" {v}%" if v else ""))
            # 词性 chip 走令牌暗色：浅底亮 chip 在暗卡上像贴了一块创可贴，
            # 且 ACCENT 只留给主行动与页签，不该烧在词性上
            chip.setStyleSheet(
                f"background:{WORLD_2};color:{INK_DIM};border:1px solid {LINE_SOFT};"
                f"border-radius:4px;padding:2px 8px;font-size:11px;")
            self.pos_row.insertWidget(self.pos_row.count() - 1, chip)
        self.pos_wrap.setVisible(self.pos_row.count() > 1)

        senses = entry.get("senses") or []
        if not senses and entry.get("definition"):
            senses = entry["definition"]
        if not senses:
            senses = ["（词典未给出中文释义）"]
        self._render_senses(senses)

        raw = entry.get("definition") or []
        dlines = raw if isinstance(raw, list) else [raw]
        dlines = [str(ln).strip() for ln in dlines if str(ln).strip()][:2]
        if dlines and "；".join(dlines) not in " ".join(senses):
            self.def_lab.setText(_clip("；".join(dlines), 180))
            self.def_lab.show()

        forms = entry.get("forms") or {}
        if forms:
            parts = [f"{k} {v}" for k, v in list(forms.items())[:4]]
            self.form_lab.setText("词形：" + " · ".join(parts))
            self.form_lab.show()

        tags = entry.get("tags") or []
        if entry.get("collins"):
            tags = [f"柯林斯 {entry['collins']}★"] + tags
        if entry.get("oxford"):
            tags = ["牛津 3000"] + tags
        for t in tags[:5]:
            chip = QLabel(t)
            # 考纲/词频标签走暖炭贴条一族：与「本句语境」同族但更弱
            chip.setStyleSheet(
                f"background:{SLIP_2};color:#D9B380;border:1px solid {SLIP_LINE_SOFT};"
                "border-radius:4px;padding:2px 8px;font-size:11px;")
            self.tag_row.insertWidget(self.tag_row.count() - 1, chip)
        self.tag_wrap.setVisible(self.tag_row.count() > 1)

    def _render_senses(self, senses: list[str]):
        while self.sense_box.count():
            it = self.sense_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        shown = senses if self._expanded else senses[:MAX_SENSES]
        for s in shown:
            lab = QLabel(_clip(s))
            lab.setWordWrap(True)
            lab.setStyleSheet(f"color:{INK};font-size:13px;")
            self.sense_box.addWidget(lab)
        rest = len(senses) - len(shown)
        if rest > 0:
            self.more_btn.setText(f"展开其余 {rest} 条")
            self.more_btn.show()
        elif self._expanded and len(senses) > MAX_SENSES:
            self.more_btn.setText("收起")
            self.more_btn.show()
        else:
            self.more_btn.hide()

    def _toggle_more(self):
        self._expanded = not self._expanded
        if self._entry is not None:
            senses = self._entry.get("senses") or self._entry.get("definition") or []
            self._render_senses(senses)

    def show_message(self, text: str, hint: str = ""):
        self.clear()
        # 消息态不是空态：标题左对齐、提到主墨色，补救办法跟在下面一行
        self.hint_lab.setAlignment(Qt.AlignmentFlag.AlignLeft
                                   | Qt.AlignmentFlag.AlignVCenter)
        self.hint_lab.setMinimumHeight(0)
        self.hint_lab.setStyleSheet(f"color:{INK};font-weight:600;")
        self.hint_lab.setText(text)
        self.hint_lab.show()
        if hint:
            self.form_lab.setText(hint)
            self.form_lab.show()

    def show_fallback(self, text: str, translation: str):
        self.clear()
        self._fallback = (text, translation)
        self.hint_lab.hide()
        self.word_lab.setText(text)
        self.word_lab.show()
        self.phon_lab.setText("")
        self.note_lab.setText("词典未收录 · 下面是模型直译")
        self.note_lab.show()
        lab = QLabel(_clip(translation, 400))
        lab.setWordWrap(True)
        lab.setStyleSheet(f"color:{INK};font-size:14px;")
        self.sense_box.addWidget(lab)
        self.play_btn.hide()            # 直译文本没有音标，别留发音按钮
        self.set_saved(False)

    def _speak(self):
        if self._entry is not None:
            self.speak_requested.emit(self._entry["word"])
        elif self.word_lab.text():
            self.speak_requested.emit(self.word_lab.text())

    def set_saved(self, saved: bool) -> None:
        """收藏态：按钮在「＋ 生词本 / 移出生词本」之间切。

        已收藏时不能把按钮禁用——阅读中点错了就没有撤销路径，
        只能去手改 data/vocab.json。
        """
        self._in_vocab = bool(saved)
        self.add_btn.setText("移出生词本" if saved else "＋ 生词本")
        self.add_btn.setEnabled(True)
        self.add_btn.show()

    def _add(self):
        if self._in_vocab:
            word = self._entry["word"] if self._entry is not None else self.word_lab.text()
            if word:
                self.remove_requested.emit(word)
            return
        if self._entry is not None:
            self.add_requested.emit(self._entry)
        elif self._fallback is not None:
            # 模型直译的短语也能进生词本：造假条目，只填卡片实际用到的字段
            text, tr = self._fallback
            self.add_requested.emit({
                "word": text, "query": text, "senses": [tr], "phonetic": "",
                "pos": [], "tags": [], "forms": {}, "definition": [],
                "collins": 0, "oxford": False, "bnc": 0, "frq": 0,
                "found_form": "", "lemma_note": "", "own_senses": [],
            })


class WordPopup(QWidget):
    """膜上点词后的浮层：贴词出现，点外面自动关，不抢焦点。"""

    add_requested = Signal(object)
    remove_requested = Signal(str)

    def __init__(self):
        super().__init__(None, Qt.WindowType.Popup
                         | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._rect = None
        self._fit_h = 0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.card = WordCardView()
        self.card.setMinimumWidth(340)
        # 长词条（go/take 展开二十多条义项）会比屏幕还高：卡外面套一层滚动区，
        # 视口高度按内容与屏幕夹住——不套的话展开后浮层被顶出屏幕，底部义项
        # 既看不到也滚不到（查词页有 _fit_result 兜，浮层原来什么都没有）。
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(self.card)
        hl.addStretch(1)
        self.scroll.setWidget(holder)
        lay.addWidget(self.scroll)
        # 固定宽度：卡内 QLabel 换行高度随宽度变，宽度跟着内容自动算会来回抖。
        self.setFixedWidth(420)
        self.card.installEventFilter(self)
        self.card.add_requested.connect(self.add_requested)
        self.card.remove_requested.connect(self.remove_requested)
        self.card.speak_requested.connect(lambda w: speaker().say(w))

    def _fit(self, g=None) -> bool:
        """按卡片自然高设视口高度；返回是否变化（用于决定要不重新摆位）。"""
        lay = self.card.layout()
        hint = lay.sizeHint().height() if lay is not None else self.card.sizeHint().height()
        hint = max(hint, self.card.minimumSizeHint().height())
        if g is None:
            scr = self.screen() or QGuiApplication.primaryScreen()
            g = scr.availableGeometry() if scr is not None else None
        cap = max(200, g.height() - 60) if g is not None else 560
        # +2：QLabel 换行后 sizeHint 与实际排版常差 1px，不留余量会凭空出现
        # 一条只有 1px 可滚的滚动条。
        view = max(60, min(hint + 2, cap))
        if view == self._fit_h:
            return False
        self._fit_h = view
        self.scroll.setFixedHeight(view)
        return True

    def eventFilter(self, obj, ev):
        # 点「展开其余 N 条」后卡片变高：重设视口并就地重摆，否则新内容被裁掉。
        if obj is getattr(self, "card", None) and ev.type() == QEvent.Type.LayoutRequest:
            if self._fit() and self._rect is not None:
                self.adjustSize()
                self._place(self._rect)
        return super().eventFilter(obj, ev)


    def show_entry_at(self, entry: dict, rect, in_vocab: bool = False,
                      rank_gloss: str = "", rank_note: str = "",
                      pending: bool = False):
        self.card.show_entry(entry, in_vocab=in_vocab, rank_gloss=rank_gloss,
                             rank_note=rank_note, pending=pending)
        self._place(rect)

    def apply_rank(self, entry: dict, in_vocab: bool, gloss: str, note: str = ""):
        """后台兜底结果回来：只补一条建议，位置和可见性都不变。"""
        if not self.isVisible():
            return
        self.card.show_entry(entry, in_vocab=in_vocab, rank_gloss=gloss, rank_note=note)
        if self._rect is not None:
            self._place(self._rect)

    def show_loading_at(self, text: str, rect):
        """模型直译要几百毫秒：先把浮层立起来，别让点击看起来没反应。"""
        self.card.show_message("正在翻译…", f"「{text}」词典未收录，交给本地模型")
        self._place(rect)

    def show_text_at(self, word: str, translation: str, rect):
        self.card.show_fallback(word, translation)
        self._place(rect)

    def update_text(self, word: str, translation: str):
        """异步结果回来后就地换内容，位置沿用上一次。"""
        if not self.isVisible():
            return
        self.card.show_fallback(word, translation)
        if self._rect is not None:
            self._place(self._rect)

    def _place(self, rect):
        self._rect = rect
        try:
            center = QPoint(int(rect.center().x()), int(rect.center().y()))
        except Exception:
            center = QPoint()
        # 词在哪块屏，浮层就贴哪块屏：夹回主屏等于弹到用户看不见的地方。
        # 视口高度也按这块屏的可用高度算，副屏更矮时才不会溢出。
        scr = QGuiApplication.screenAt(center) or self.screen()
        g = scr.availableGeometry() if scr is not None else None
        self._fit(g)
        self.adjustSize()
        w, h = self.width(), self.height()
        try:
            x = int(rect.right()) + 10
            y = int(rect.top()) - 6
        except Exception:
            x = y = 200
        if g is not None:
            if x + w > g.right():
                x = max(g.left() + 4, int(rect.left()) - w - 10)
            y = max(g.top() + 6, min(y, g.bottom() - h - 6))
        self.move(x, y)
        self.show()


class _Fallback(QObject):
    """模型直译的后台线程：hymt/qwen 可能要几百毫秒，不能卡 UI。"""

    done = Signal(str, str, str)      # text, translation, error

    def run(self, service, text: str, target: str):
        def work():
            try:
                out = service.translate([text], target)
                self.done.emit(text, (out or [""])[0], "")
            except Exception as exc:
                self.done.emit(text, "", f"{type(exc).__name__}: {exc}")
        threading.Thread(target=work, daemon=True, name="study-fallback").start()


class _FitScroll(QScrollArea):
    """结果视口：期望高度由外部 set_view 管，且不把页面最小高度顶上去。

    两个坑都在这里兜：
      * QScrollArea 在 widgetResizable 下会把内容卡的 minimumSizeHint 计入自己的
        minimumSizeHint——长词条展开后卡片自然高上千，页面最小高度跟着上千；
      * setFixedHeight 会把最小高度也钉死在视口高，窗口撑大后同样收不回去。
    所以改成「sizeHint=视口高、上限=视口高、下限=96」：空间不够时布局先压
    生词本（stretch 1），再压视口，窗口始终能收放。内容超出走内部滚动。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._view = 96

    def set_view(self, h: int):
        self._view = int(h)
        self.setMaximumHeight(self._view)
        self.updateGeometry()

    def sizeHint(self):  # noqa: N802
        return QSize(self.width(), self._view)

    def minimumSizeHint(self):  # noqa: N802
        return QSize(0, self.minimumHeight())


class StudyPage(QWidget):
    """查词页：输入 → 卡片 → 生词本；同时管屏幕点词开关。"""

    def __init__(self, lexicon: Lexicon, vocab, service, target_get,
                 peek=None, cfg=None, save_cb=None):
        super().__init__()
        self.lexicon = lexicon
        self.vocab = vocab
        self.service = service
        self.target_get = target_get
        self.peek = peek
        self.cfg = cfg
        self.save_cb = save_cb
        self._pending = ""
        self._fallback = _Fallback()
        self._fallback.done.connect(self._on_fallback)
        self._build()
        self.refresh_vocab()

    # ---- UI ----
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 12)
        root.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(eyebrow("查词", "LOOKUP"))
        titles.addWidget(label("查词", "display"))
        head.addLayout(titles, 1)
        self.click_check = QCheckBox("屏幕上点词")
        self.click_check.setToolTip(
            "开启后翻译膜常驻行间注：点英文单词出词卡，按住拖过 2–6 个相邻词出短语卡；"
            "生词本里的词在原文上淡黄高亮。膜内按 F8 可切回原生覆盖。")
        if self.cfg is not None:
            self.click_check.setChecked(bool(self.cfg.get("learning_enabled", False)))
        head.addWidget(self.click_check)
        root.addLayout(head)
        sub = label("离线词典 ECDICT · 单词查词典，短语查短语表，整句走翻译引擎", "faint")
        root.addWidget(sub)
        root.addWidget(vspace(12))

        # 01 查询：输入框与结果卡是同一个动作循环（输入→看卡→再输入），
        # 不再拆成「01 查询 / 02 释义」两个编号分区——中间那层标题加间距
        # 纯属过路费，省下来的高度全给结果卡。
        s1 = Section("01", "查询", "SEARCH", card=False)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("输入单词或短语，例如 running / take into account")
        self.edit.setClearButtonEnabled(True)
        self.edit.returnPressed.connect(self._on_enter)
        self.edit.textEdited.connect(self._on_typing)
        row.addWidget(self.edit, 1)
        self.go_btn = QPushButton("查询")
        self.go_btn.setObjectName("primary")
        self.go_btn.clicked.connect(self._on_enter)
        row.addWidget(self.go_btn)
        s1.add_layout(row)
        root.addWidget(s1)

        self.completer = QCompleter([], self)
        self.completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.completer.setFilterMode(Qt.MatchFlag.MatchStartsWith)
        self.completer.setMaxVisibleItems(8)
        self.completer.activated.connect(self._on_pick)
        self.edit.setCompleter(self.completer)

        root.addWidget(vspace(10))

        self.card = WordCardView()
        self.card.add_requested.connect(self._on_add)
        self.card.remove_requested.connect(self._on_remove)
        self.card.speak_requested.connect(lambda w: speaker().say(w))
        scroll = _FitScroll()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(self.card)
        hl.addStretch(1)
        scroll.setWidget(holder)
        scroll.setMinimumHeight(96)
        # 结果卡按内容长：内容少时不撑空白，内容长时给够高度再内部滚
        scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.scroll = scroll
        self._fit_h = 0
        # 卡内一切变化（换词、展开、切生词）都会触发 LayoutRequest，这里统一把视口高度对上内容
        self.card.installEventFilter(self)
        root.addWidget(self.scroll)

        # 查询反馈贴着结果卡：直译进度 / 拼写候选 / 失败原因都是这次查询的事，
        # 原先落在页尾，隔着整个生词本，查词的人根本看不见。
        root.addWidget(vspace(6))
        self.status = label("", "faint")
        self.status.setWordWrap(True)
        self.status.hide()
        root.addWidget(self.status)

        root.addWidget(vspace(12))
        root.addWidget(hairline())
        root.addWidget(vspace(10))

        # 02 生词本：收藏与回看是第二优先级，独立成区，保底高度不被结果卡吃掉
        vh = QHBoxLayout()
        vh.setSpacing(8)
        vh.addWidget(label("02", "secno"))
        self.vocab_title = label("生词本", "field")
        vh.addWidget(self.vocab_title)
        vh.addWidget(label("VOCAB", "seccode"))
        vh.addWidget(label("单击重查 · Del 移出", "mono"))
        vh.addStretch(1)
        self.del_btn = QPushButton("移出")
        self.del_btn.setObjectName("link")
        self.del_btn.setToolTip("把选中的词移出生词本（也可按 Delete 键）")
        self.del_btn.setEnabled(False)
        self.del_btn.clicked.connect(lambda: self._del_selected())
        vh.addWidget(self.del_btn)
        self.export_md_btn = QPushButton("导出 Markdown")
        self.export_md_btn.setObjectName("link")
        self.export_md_btn.clicked.connect(self._export_md)
        vh.addWidget(self.export_md_btn)
        self.export_csv_btn = QPushButton("导出 CSV")
        self.export_csv_btn.setObjectName("link")
        self.export_csv_btn.clicked.connect(self._export_csv)
        vh.addWidget(self.export_csv_btn)
        root.addLayout(vh)
        root.addWidget(vspace(8))

        self.vocab_list = QListWidget()
        self.vocab_list.setObjectName("vocab")
        # 内凹底 + 行 hover/选中：列表是一块「库」，与上方工作区在材质上分开
        self.vocab_list.setStyleSheet(
            "QListWidget#vocab{background:%s;border:1px solid %s;"
            "border-radius:10px;padding:4px;}"
            "QListWidget#vocab::item{padding:6px 8px;border-radius:6px;color:%s;}"
            "QListWidget#vocab::item:hover{background:%s;}"
            "QListWidget#vocab::item:selected{background:#2A313D;color:%s;}"
            % (WELL, LINE_SOFT, INK, WORLD_2, INK))
        self.vocab_list.setMinimumHeight(VOCAB_MIN)
        self.vocab_list.itemClicked.connect(self._on_vocab_clicked)
        self.vocab_list.itemSelectionChanged.connect(self._sync_del_btn)
        self.vocab_list.installEventFilter(self)     # 选中后按 Delete 直接移出
        self.vocab_hint = label("查到的词点「＋ 生词本」收进来，之后在这里点一下就能重查。", "faint")
        self.vocab_hint.setWordWrap(True)
        self.vocab_hint.setContentsMargins(4, 8, 0, 0)
        root.addWidget(self.vocab_list, 1)
        root.addWidget(self.vocab_hint)
        # 富余高度全归生词本列表（stretch 1）；空本时列表隐藏，由这个
        # 0 权重 stretch 兜底吸走空白，QLabel 才不会被平摊拉成一条条横带。
        root.addStretch(0)

        self.click_check.toggled.connect(self._on_click_toggle)

    def _set_status(self, text: str):
        """查询状态行：有话说才占位，没话说整行让出来给结果卡。"""
        self.status.setText(text)
        self.status.setVisible(bool(text))

    # ---- 输入 ----
    def _on_typing(self, text: str):
        t = text.strip()
        if len(t) < 2:
            return
        words = self.lexicon.suggest(t, 8)
        self.completer.model().setStringList(words)
        self.completer.complete()

    def _on_pick(self, text: str):
        self.edit.setText(text)
        self.lookup(text)

    def _on_enter(self):
        self.lookup(self.edit.text())

    def lookup(self, text: str):
        t = (text or "").strip()
        if not t:
            return
        # 任何一次新查询都作废在途的直译结果：否则"先查短语（在等模型）→
        # 再查单词（词典命中）"时，短语的旧结果回来会把词典卡整块覆盖掉。
        self._pending = ""
        if not self.lexicon.available():
            self.card.show_message("词典未就绪",
                                   "运行 tools/build_lexicon.py 生成 data/dict/ecdict.db")
            return
        entry = self.lexicon.lookup(t)
        if entry is not None:
            self.card.show_entry(entry, in_vocab=self._in_vocab(entry["word"]))
            self._set_status("")
            return
        # 单词查不到：先给拼写建议，别急着调模型
        if self.lexicon.is_word(t):
            cands = self.lexicon.correct(t)
            if cands:
                best = self.lexicon.lookup(cands[0])
                if best is not None:
                    self.card.show_entry(best, in_vocab=self._in_vocab(best["word"]))
                    self.card.note_lab.setText(
                        f"词典没有「{t}」，已按「{best['word']}」显示")
                    self.card.note_lab.show()
                    alts = " / ".join(cands[1:4])
                    self._set_status(f"其它候选：{alts}" if alts else "")
                    return
            self.card.show_message(f"词典里没有「{t}」",
                                   "换个拼写，或按回车用模型直译")
            self._set_status("")
            return
        self._set_status("词典未收录，正在用本地模型直译…")
        self._pending = t
        self._fallback.run(self.service, t, self.target_get())

    def _on_fallback(self, text: str, translation: str, error: str):
        if text != self._pending:
            return
        if error:
            self.card.show_message("翻译失败", error)
            self._set_status("")
            return
        self.card.show_fallback(text, translation or "（没有查到释义）")
        self._set_status("")

    # ---- 生词本 ----
    def _in_vocab(self, word: str) -> bool:
        return any(it["word"].lower() == word.lower() for it in self.vocab.all())

    def _on_add(self, entry: dict):
        ok = self.vocab.add(entry["word"], save_meaning(entry))
        self._set_status("已加入生词本" if ok else "已在生词本里")
        self.card.set_saved(True)       # 就地切按钮，不重建卡片（保留展开状态）
        self.refresh_vocab()

    def _on_remove(self, word: str):
        self.vocab.remove(word)
        self.card.set_saved(False)
        self._set_status(f"已移出生词本：{word}")
        self.refresh_vocab()

    def add_word(self, word: str, meaning: str = "", context: str = "") -> bool:
        ok = self.vocab.add(word, meaning, context)
        if ok:
            self.refresh_vocab()
        return ok

    def _sync_del_btn(self):
        self.del_btn.setEnabled(self.vocab_list.currentItem() is not None)

    def _confirm_remove(self, word: str) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle("移出生词本")
        box.setText(f"从生词本移除「{word}」？")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)       # 破坏性操作默认「否」
        return box.exec() == QMessageBox.Yes

    def _del_selected(self, ask: bool = True):
        """移出选中的词；ask=False 供测试跳过确认框。"""
        item = self.vocab_list.currentItem()
        if item is None:
            return
        word = item.data(Qt.ItemDataRole.UserRole)
        if not word:
            return
        if ask and not self._confirm_remove(word):
            return
        self.vocab.remove(word)
        self._set_status(f"已移出生词本：{word}")
        entry = self.card._entry
        if entry is not None and entry["word"].lower() == word.lower():
            self.card.set_saved(False)       # 卡片正显示这个词，按钮一起回位
        self.refresh_vocab()

    def refresh_vocab(self):
        n = len(self.vocab)
        self.vocab_title.setText(f"生词本（{n}）")
        self.vocab_list.clear()
        items = self.vocab.all()
        if n == 0:
            self.vocab_hint.setText(
                "查到的词点「＋ 生词本」收进来，之后在这里点一下就能重查。")
        elif n > LIST_CAP:
            self.vocab_hint.setText(
                f"共 {n} 条，列表只显示最近 {LIST_CAP} 条；导出包含全部。")
        self.vocab_hint.setVisible(n == 0 or n > LIST_CAP)
        self.vocab_list.setVisible(n > 0)
        for it in items[:LIST_CAP]:
            meaning = it.get("meaning", "")
            text = it["word"] + (f"   {meaning[:40]}" if meaning else "")
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, it["word"])
            # 行内释义截到 40 字，完整释义和采集语境放 tooltip：回看时不丢信息
            tip = meaning
            if it.get("context"):
                tip = (tip + "\n" if tip else "") + it["context"]
            if tip:
                item.setToolTip(tip)
            self.vocab_list.addItem(item)
        self._sync_del_btn()
        # 同步到膜：阅读时生词淡黄高亮
        if self.peek is not None:
            try:
                self.peek.mem.set_vocab([it["word"] for it in items])
            except Exception:
                pass

    def _on_vocab_clicked(self, item: QListWidgetItem):
        w = item.data(Qt.ItemDataRole.UserRole)
        if w:
            self.edit.setText(w)
            self.lookup(w)

    def _export_md(self):
        out = Path(self.vocab.path).with_suffix(".md")
        try:
            self.vocab.export_md(out)
            self._set_status(f"已导出 {out}")
        except Exception as exc:
            self._set_status(f"导出失败：{exc}")

    def _export_csv(self):
        try:
            out = Path(self.vocab.path).with_suffix(".csv")
            with out.open("w", encoding="utf-8-sig", newline="") as fh:
                wr = csv.writer(fh)
                wr.writerow(["word", "meaning", "context"])
                for it in self.vocab.all():
                    wr.writerow([it["word"], it.get("meaning", ""), it.get("context", "")])
            self._set_status(f"已导出 {out}")
        except Exception as exc:
            self._set_status(f"导出失败：{exc}")

    # ---- 结果卡高度 / 列表快捷键 ----
    def eventFilter(self, obj, ev):
        if obj is getattr(self, "card", None) and ev.type() == QEvent.Type.LayoutRequest:
            self._fit_result()
        if (obj is getattr(self, "vocab_list", None)
                and ev.type() == QEvent.Type.KeyPress
                and ev.key() == Qt.Key.Key_Delete):
            self._del_selected()
            return True
        return super().eventFilter(obj, ev)

    def _fit_result(self):
        """卡片内容变了就把滚动视口对到卡片自然高；超过上限才让它内部滚。

        不这么做，长词条会被视口按 96 的小高度拦腰切一刀，卡片圆角也看不见。
        QLabel 自动换行时 QWidget.sizeHint 会偏小，这里直接按卡内布局要的高度算。
        上限不再拍 340 这种硬数：窗口高减去固定 chrome 和生词本保底，
        大窗里长词条能多看几十行，小窗里生词本也不会被结果卡挤没。
        """
        if getattr(self, "scroll", None) is None:
            return
        lay = self.card.layout()
        hint = lay.sizeHint().height() if lay is not None else self.card.sizeHint().height()
        hint = max(hint, self.card.minimumSizeHint().height())
        cap = max(160, self.height() - self._chrome_height() - VOCAB_MIN)
        view = max(self.scroll.minimumHeight(), min(hint, cap))
        if self.card.minimumHeight() != hint:
            self.card.setMinimumHeight(hint)          # 卡本身不许被压扁，超出部分交给滚动条
        if view != self._fit_h:
            self._fit_h = view
            self.scroll.set_view(view)

    def _chrome_height(self) -> int:
        """根布局里除结果视口与生词本列表外的固定高度（含边距）。

        用布局自己的账而不是手写常数：以后加一行提示、多一个按钮，
        结果区上限自动跟着对。隐藏控件（空状态行、空本提示）不计入。
        """
        lay = self.layout()
        if lay is None:
            return 280
        total = 0
        for i in range(lay.count()):
            it = lay.itemAt(i)
            w = it.widget()
            if w is self.scroll or w is self.vocab_list:
                continue
            if w is not None and not w.isVisibleTo(self):
                continue
            total += it.sizeHint().height()
        m = lay.contentsMargins()
        return total + m.top() + m.bottom()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        # 窗口变矮时重新算上限，把过高的结果区收回来
        if getattr(self, "scroll", None) is not None:
            self._fit_h = 0
            self._fit_result()

    # ---- 屏幕点词 ----
    def _on_click_toggle(self, on: bool):
        if self.cfg is not None:
            self.cfg["learning_enabled"] = bool(on)
            # 学习模式隐含膜：开时把膜拉起，关时连膜一起收掉，
            # 否则膜还挂在屏上、钩子还在收键，配置却以为它关了。
            self.cfg["peek_enabled"] = bool(on)
            if self.save_cb:
                self.save_cb(self.cfg)
        if self.peek is None:
            return
        if on:
            self.peek.set_enabled(True)
            self.peek.set_learning(True)
            self._set_status("屏幕点词已开：点词出卡，拖过相邻几个词出短语卡")
        else:
            self.peek.set_learning(False)
            self.peek.set_enabled(False)
            self._set_status("屏幕点词已关")

    def set_clicked(self, on: bool):
        """外部（托盘/配置恢复）同步开关，不重复触发副作用。"""
        self.click_check.blockSignals(True)
        self.click_check.setChecked(bool(on))
        self.click_check.blockSignals(False)
