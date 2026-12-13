"""词卡状态机：错误态不留按钮、长词条可滚动、迟到的直译不覆盖新卡。

这三条都是用户能直接看到的毛病：
  * 「词典里没有」的卡片上还挂着「发音」和「已在生词本」；
  * 浮层展开二十多条义项后高度被裁掉，且没有滚动条；
  * 点词 A（等模型）后马上点词 B，A 的结果回来把 B 的卡替换掉。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QRectF  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.lexicon import Lexicon  # noqa: E402
from app.ui_study import LIST_CAP, StudyPage, WordCardView, WordPopup  # noqa: E402

LEX = Lexicon()


class _FakeVocab:
    path = "vocab.json"

    def __init__(self):
        self.items: list[dict] = []

    def all(self):
        return list(reversed(self.items))

    def add(self, word, meaning="", context=""):
        if any(it["word"].lower() == word.lower() for it in self.items):
            return False
        self.items.append({"word": word, "meaning": meaning, "context": context})
        return True

    def remove(self, word):
        self.items = [it for it in self.items if it["word"].lower() != word.lower()]

    def __len__(self):
        return len(self.items)


class _GatedService:
    """translate 卡在 gate 上，模拟"模型还没回来"。"""

    def __init__(self):
        self.gate = threading.Event()

    def translate(self, texts, target):
        self.gate.wait(3)
        return ["旧直译"]


class TestCardButtons(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.card = WordCardView()

    def tearDown(self):
        self.card.deleteLater()
        self.app.processEvents()

    @unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
    def test_message_hides_stale_buttons(self):
        self.card.show_entry(LEX.lookup("perceive"), in_vocab=True)
        self.assertFalse(self.card.play_btn.isHidden())
        self.assertEqual(self.card.add_btn.text(), "移出生词本")

        self.card.show_message("词典里没有「blorptastic」", "换个拼写")
        self.assertTrue(self.card.play_btn.isHidden())
        self.assertTrue(self.card.add_btn.isHidden())

    def test_fallback_keeps_add_but_drops_phonetic(self):
        # 先摆一张带音标、且已收藏的词卡，再切到模型直译
        self.card.show_message("x")          # 无 entry 时也能走直译
        self.card.show_fallback("blorptastic", "（模型直译）")
        self.assertTrue(self.card.play_btn.isHidden())
        self.assertFalse(self.card.add_btn.isHidden())
        self.assertTrue(self.card.add_btn.isEnabled())
        self.assertEqual(self.card.add_btn.text(), "＋ 生词本")

    @unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
    def test_domain_only_sense_shown_on_card(self):
        # online 只有 "[计] 联机" 这一条领域义：卡片上要看到中文，而不是英文 definition
        self.card.show_entry(LEX.lookup("online"))
        lab = self.card.sense_box.itemAt(0).widget()
        self.assertIsNotNone(lab)
        self.assertEqual(lab.text(), "联机")


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestSavedToggle(unittest.TestCase):
    """收藏按钮是双向的：已收藏时点一下 = 移出，而不是灰掉。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.card = WordCardView()
        self.got: list[str] = []
        self.card.remove_requested.connect(self.got.append)

    def tearDown(self):
        self.card.deleteLater()
        self.app.processEvents()

    def test_text_follows_state(self):
        self.card.show_entry(LEX.lookup("perceive"), in_vocab=True)
        self.assertEqual(self.card.add_btn.text(), "移出生词本")
        self.assertTrue(self.card.add_btn.isEnabled())

        self.card.set_saved(False)
        self.assertEqual(self.card.add_btn.text(), "＋ 生词本")

    def test_click_when_saved_emits_remove(self):
        self.card.show_entry(LEX.lookup("perceive"), in_vocab=True)
        self.card.add_btn.click()
        self.assertEqual(self.got, ["perceive"])

    def test_click_when_unsaved_does_not_remove(self):
        self.card.show_entry(LEX.lookup("perceive"), in_vocab=False)
        self.card.add_btn.click()
        self.assertEqual(self.got, [])


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestVocabListActions(unittest.TestCase):
    """生词本列表：选中才能移出、移出后列表/按钮跟着更新、超 200 条有提示。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _page(self, n: int = 0):
        vocab = _FakeVocab()
        for i in range(n):
            vocab.add(f"w{i:03d}", f"义{i}")
        page = StudyPage(LEX, vocab, _GatedService(), lambda: "zh")
        return page, vocab

    def test_delete_button_follows_selection(self):
        page, _ = self._page(3)
        self.assertFalse(page.del_btn.isEnabled())
        page.vocab_list.setCurrentRow(0)
        self.assertTrue(page.del_btn.isEnabled())
        page.deleteLater()
        self.app.processEvents()

    def test_del_selected_removes_word(self):
        page, vocab = self._page(3)
        page.vocab_list.setCurrentRow(0)          # all() 倒序，row0 是最新的 w002
        page._del_selected(ask=False)
        self.assertEqual([it["word"] for it in vocab.items], ["w000", "w001"])
        self.assertEqual(page.vocab_list.count(), 2)
        self.assertFalse(page.del_btn.isEnabled())
        page.deleteLater()
        self.app.processEvents()

    def test_list_cap_hint(self):
        page, _ = self._page(LIST_CAP + 5)
        self.assertEqual(page.vocab_list.count(), LIST_CAP)
        self.assertFalse(page.vocab_hint.isHidden())
        self.assertIn(str(LIST_CAP + 5), page.vocab_hint.text())
        page.deleteLater()
        self.app.processEvents()

    def test_delete_key_removes_selected(self):
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent
        page, vocab = self._page(2)
        page._confirm_remove = lambda word: True      # 跳过确认框
        page.vocab_list.setCurrentRow(0)
        ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete,
                       Qt.KeyboardModifier.NoModifier)
        self.assertTrue(page.eventFilter(page.vocab_list, ev))
        self.assertEqual(len(vocab.items), 1)
        page.deleteLater()
        self.app.processEvents()

    def test_add_word_keeps_context(self):
        page, vocab = self._page()
        page.add_word("perceive", "vt. 感觉", "We perceive the world through senses.")
        self.assertEqual(vocab.items[0]["context"], "We perceive the world through senses.")
        page.deleteLater()
        self.app.processEvents()


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestVocabRemove(unittest.TestCase):
    """查词页移除：书籍里删掉、卡片按钮回「＋ 生词本」、列表跟着清空。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_remove_from_card(self):
        vocab = _FakeVocab()
        vocab.add("perceive", "vt. 感觉")
        page = StudyPage(LEX, vocab, _GatedService(), lambda: "zh")
        page.lookup("perceive")
        self.assertEqual(page.card.add_btn.text(), "移出生词本")

        page.card.add_btn.click()
        self.assertEqual(vocab.items, [])
        self.assertEqual(page.card.add_btn.text(), "＋ 生词本")
        self.assertEqual(page.vocab_list.count(), 0)
        page.deleteLater()
        self.app.processEvents()


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestPopupScroll(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_expanded_entry_scrolls_inside_screen(self):
        entry = LEX.lookup("go")
        entry["senses"] = list(entry["senses"]) + [f"额外义项 {i}" for i in range(40)]
        popup = WordPopup()
        popup.show_entry_at(entry, QRectF(120, 120, 80, 20))
        self.app.processEvents()
        cap = popup.screen().availableGeometry().height() - 60
        self.assertLessEqual(popup.scroll.height(), cap,
                             "视口高度不能被内容顶出屏幕")
        self.assertFalse(popup.scroll.verticalScrollBar().maximum() > 0,
                         "义项少时不该出现滚动条")

        popup.card._toggle_more()
        self.app.processEvents()
        self.app.processEvents()
        self.assertGreater(popup.scroll.verticalScrollBar().maximum(), 0,
                           "展开后超出部分要能滚到")
        self.assertLessEqual(popup.scroll.height(), cap)
        self.assertLessEqual(popup.height(), cap + 20)
        popup.deleteLater()
        self.app.processEvents()


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestLateFallback(unittest.TestCase):
    """迟到的模型直译不能覆盖已经查到的词典卡。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_stale_translation_is_dropped(self):
        svc = _GatedService()
        page = StudyPage(LEX, _FakeVocab(), svc, lambda: "zh")
        page.lookup("blorptastic phrase")      # 含空格 → 走模型直译
        self.assertEqual(page._pending, "blorptastic phrase")

        page.lookup("perceive")                # 词典命中：作废在途直译
        self.assertEqual(page._pending, "")
        self.assertEqual(page.card.word_lab.text(), "perceive")

        svc.gate.set()
        for _ in range(100):
            self.app.processEvents()
            time.sleep(0.005)
        self.assertEqual(page.card.word_lab.text(), "perceive",
                         "旧直译把词典卡拉掉了")
        page.deleteLater()
        self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
