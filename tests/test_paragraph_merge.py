"""段落续行合并的回归测试：换行被拆开的正文要整段进翻译，独立条目不能被误并。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.vision import TextBlock, group_lines, merge_paragraphs  # noqa: E402


def lines_blocks(texts: list[str], *, h: int = 20, pitch: int = 32,
                 x: int = 80, w: int = 600) -> list[TextBlock]:
    """一列左对齐的行框。默认 pitch=32/h=20：gap=12=0.6×行高，超过旧的
    0.55 阈值，正是网页正文（行高 1.6–1.8）合不上段落的区间。"""
    return [TextBlock(rect=(x, 100 + i * pitch, w, h), text=t)
            for i, t in enumerate(texts)]


class TestParagraphContinuation(unittest.TestCase):
    WRAPPED = [
        "multilingual automatic speech recognition (asr)",
        "model designed for high-throughput speech-to-text",
        "transcription. it extends the parakeet-tdt-0.6b-v2",
        "model by expanding language support from english",
        "to 25 european languages. the model automatically",
        "detects the language of the audio and transcribes it",
        "without requiring additional prompting. it is part of a",
        "series of models that leverage the granary [1, 2]",
        "multilingual corpus as their primary training dataset.",
    ]

    def test_wrapped_prose_merges_at_web_line_spacing(self):
        paras = merge_paragraphs(group_lines(lines_blocks(self.WRAPPED)))
        self.assertEqual(len(paras), 1)
        self.assertEqual(paras[0].meta.get("lines"), len(self.WRAPPED))
        for t in self.WRAPPED:
            self.assertIn(t, paras[0].text)

    def test_beyond_relaxed_gap_still_splits(self):
        texts = ["This is a long first line of a sentence",
                 "that continues on the next line"]
        paras = merge_paragraphs(group_lines(lines_blocks(texts, pitch=44)))
        self.assertEqual(len(paras), 2)

    def test_terminal_punctuation_stops_relaxed_merge(self):
        texts = ["The first sentence ends here.",
                 "The second sentence starts here.",
                 "And the third one follows."]
        paras = merge_paragraphs(group_lines(lines_blocks(texts)))
        self.assertEqual(len(paras), 3)

    def test_capitalised_continuation_after_dangling_word(self):
        paras = merge_paragraphs(group_lines(lines_blocks(
            ["The model was developed by", "Google in 2023."])))
        self.assertEqual(len(paras), 1)

    def test_continuation_ending_with_comma_or_colon(self):
        texts = [
            "supported languages:",
            "bulgarian (bg), croatian (hr), czech (cs), danish (da),",
            "dutch (nl), english (en), estonian (et), finnish (fi),",
            "russian (ru), ukrainian (uk)",
        ]
        paras = merge_paragraphs(group_lines(lines_blocks(texts)))
        self.assertEqual(len(paras), 1)
        self.assertEqual(paras[0].meta.get("lines"), len(texts))

    def test_stacked_ui_labels_stay_separate(self):
        for labels in (["Back", "Apply", "Cancel"],
                       ["Open Recent", "Save As", "Print Preview"]):
            paras = merge_paragraphs(group_lines(lines_blocks(labels)))
            self.assertEqual(len(paras), len(labels), labels)

    def test_list_items_stay_separate(self):
        texts = ["Supports foo, bar,", "• New bullet item without period",
                 "• Another bullet item"]
        paras = merge_paragraphs(group_lines(lines_blocks(texts)))
        self.assertEqual(len(paras), 3)

    def test_numbered_wrapped_line_is_not_a_list_item(self):
        paras = merge_paragraphs(group_lines(lines_blocks(
            ["The price grew to", "25 dollars in 2024."])))
        self.assertEqual(len(paras), 1)

    def test_tight_spacing_still_merges_regardless_of_text(self):
        """原有契约不能变：行距很小（≤0.55 倍行高）时照旧无条件合并。"""
        paras = merge_paragraphs(group_lines(lines_blocks(
            ["First sentence.", "Second sentence.", "Third sentence."],
            pitch=26)))
        self.assertEqual(len(paras), 1)

    def test_cjk_continuation_merges_only_for_long_lines(self):
        long_lines = ["这是一个跨行显示的中文段落第一行内容",
                      "第二行继续写完剩下的句子"]
        self.assertEqual(len(merge_paragraphs(group_lines(
            lines_blocks(long_lines)))), 1)

        short_labels = ["开始游戏", "设置选项", "退出游戏"]
        self.assertEqual(len(merge_paragraphs(group_lines(
            lines_blocks(short_labels)))), 3)


class TestContinuationRespectsTableProtection(unittest.TestCase):
    def test_same_column_cells_with_continuation_text_stay_separate(self):
        """列带保护优先于续行放宽：同列相邻单元格不能因逗号结尾被并段。"""
        lh, pitch = 20, 32
        x_left, w_left = 80, 250
        x_right, w_right = 360, 200
        blocks: list[TextBlock] = []
        y = 100
        for left, right in [("Row A,", "X"), ("Row B,", ""),
                            ("Row C,", "X"), ("Row D,", "")]:
            blocks.append(TextBlock(rect=(x_left, y, w_left, lh), text=left))
            if right:
                blocks.append(TextBlock(rect=(x_right, y, w_right, lh),
                                        text=right))
            y += pitch
        paras = merge_paragraphs(group_lines(blocks))
        self.assertEqual(len(paras), 6)
        self.assertTrue(all(p.meta.get("lines", 1) == 1 for p in paras))


if __name__ == "__main__":
    unittest.main()