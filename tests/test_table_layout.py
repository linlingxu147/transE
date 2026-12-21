"""表格结构下译文排版的回归测试。

覆盖五个成因：列带检测与跨列切分、OCR 连框块重切、stale 幽灵区域、
内容变更撤下旧译文、覆盖层重叠兜底。全部不依赖真实窗口、模型或网络。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ocr import OcrEngine                                  # noqa: E402
from app.overlay import OverlayItem, _drop_overlapping         # noqa: E402
from app.pipeline import Pipeline                              # noqa: E402
from app.store import RegionStore                              # noqa: E402
from app.vision import (                                       # noqa: E402
    TextBlock, detect_column_bands, detect_column_breaks,
    group_lines, merge_paragraphs,
)

FRAME = np.zeros((400, 1000, 4), np.uint8)
FRAME[:, :, 3] = 255
FULL = (0, 0, 1000, 400)

# 紧凑两列表格：参数刻意取在 gap 阈值失效的区间内，否则测试没有约束力——
# 列间距 30px < group_lines 阈值 max(2*34, 48)=68，行距 40 留下的 gap=6px
# < merge_paragraphs 阈值 0.55*34=18.7。只有这样，列带判据才是唯一能切开
# 单元格的因素；间距一大，旧的 gap 阈值自己就能分开，测试就测不出东西。
X_LEFT, W_LEFT = 80, 250      # 左列右边界 330
X_RIGHT, W_RIGHT = 360, 500   # 右列左边界 360 → 列带 [330, 360]，中心 345
LH = 34
PITCH = 40


def table(rows: list[tuple[str, str]], pitch: int = PITCH, y0: int = 100) -> list[TextBlock]:
    """构造两列表格的 OCR 块。"""
    out: list[TextBlock] = []
    y = y0
    for left, right in rows:
        out.append(TextBlock(rect=(X_LEFT, y, W_LEFT, LH), text=left))
        out.append(TextBlock(rect=(X_RIGHT, y, W_RIGHT, LH), text=right))
        y += pitch
    return out


def paragraph(n: int = 6, pitch: int = 30) -> list[TextBlock]:
    """构造普通通栏段落：每行一个块，左缘对齐。"""
    return [TextBlock(rect=(80, 100 + i * pitch, 600, 24),
                      text=f"This is a long paragraph line {i}")
            for i in range(n)]


class TestColumnBands(unittest.TestCase):
    def test_detects_band_of_two_column_table(self):
        blocks = table([("Web search", "DuckDuckGo answers"),
                        ("Calculator", "A recursive parser"),
                        ("Web scraper", "Size-capped extraction")])
        bands = detect_column_bands(blocks)
        self.assertEqual(len(bands), 1)
        a, b = bands[0]
        self.assertGreaterEqual(a, X_LEFT + W_LEFT - 1)   # 带的左边界不早于左列右边界
        self.assertLessEqual(b, X_RIGHT + 1)              # 带的右边界不晚于右列左边界

    def test_plain_paragraph_has_no_band(self):
        # 段落行尾右侧没有块开始，判据不成立
        self.assertEqual(detect_column_bands(paragraph()), [])

    def test_single_row_is_not_a_table(self):
        # 只有一行时行内间隙不足以证明列结构（min_rows=2）
        blocks = table([("Web search", "DuckDuckGo answers")])
        self.assertEqual(detect_column_bands(blocks), [])

    def test_word_gap_is_not_a_band(self):
        # 行内词间距（2px）小于 min_band，不算列分隔
        blocks = [TextBlock(rect=(10, 10, 40, 12), text="Open"),
                  TextBlock(rect=(52, 10, 60, 12), text="Settings")]
        self.assertEqual(detect_column_bands(blocks), [])

    def test_breaks_are_band_centers(self):
        blocks = table([("A", "B"), ("B", "C"), ("C", "D")])
        bands = detect_column_bands(blocks)
        self.assertEqual(detect_column_breaks(blocks),
                         [(a + b) // 2 for a, b in bands])

    def test_merged_row_does_not_hide_band(self):
        """连框行只是不贡献间隙，不能让整条列带检测不出来。

        这是按行统计间隙相对整帧 x 投影的关键优势：投影法会被连框块把空白带
        整个填掉。
        """
        blocks = table([("Web search", "DuckDuckGo answers"),
                        ("Calculator", "A recursive parser")])
        # 第三行被 OCR 连成一个跨列框
        blocks.append(TextBlock(rect=(X_LEFT, 220, 820, LH),
                                text="Weather Real-time data"))
        self.assertEqual(len(detect_column_bands(blocks)), 1)


class TestGroupLinesColumns(unittest.TestCase):
    def test_cells_stay_separate(self):
        blocks = table([("Web search", "DuckDuckGo answers"),
                        ("Calculator", "A recursive parser"),
                        ("Web scraper", "Size-capped extraction")])
        lines = group_lines(blocks)
        self.assertEqual(len(lines), 6)
        for b in lines:
            # 每个块都落在单一列内，不横跨列带
            self.assertFalse(b.rect[0] < X_LEFT + W_LEFT and
                             b.rect[0] + b.rect[2] > X_RIGHT)

    def test_long_left_cell_reaching_into_band_still_splits(self):
        """左列文字伸进列带时仍要切开。

        列带是"所有行左列最右边界 → 右列最左边界"的并集，某行左列特别长会
        伸进带里。带中心是 345，这里让左块右边界落在 350——用带中心判断会
        判成"没跨列"而漏切，用带区间才正确。
        """
        blocks = table([("Web search", "DuckDuckGo answers"),
                        ("Calculator", "A recursive parser")])
        blocks.append(TextBlock(rect=(X_LEFT, 220, 270, LH), text="A rather long left cell"))
        blocks.append(TextBlock(rect=(X_RIGHT, 220, W_RIGHT, LH), text="Real-time data"))
        lines = group_lines(blocks)
        self.assertEqual(len(lines), 6)

    def test_inline_small_gap_still_merges(self):
        blocks = [TextBlock(rect=(10, 10, 40, 12), text="Open"),
                  TextBlock(rect=(52, 10, 60, 12), text="Settings")]
        self.assertEqual(len(group_lines(blocks)), 1)

    def test_inline_large_gap_still_splits(self):
        blocks = [TextBlock(rect=(10, 10, 40, 12), text="Open"),
                  TextBlock(rect=(600, 10, 60, 12), text="Settings")]
        self.assertEqual(len(group_lines(blocks)), 2)


class TestMergeParagraphsInTable(unittest.TestCase):
    def test_cells_in_same_column_are_not_merged(self):
        """同列相邻行是两个单元格，不能并成段落。

        表格同列天然满足"左缘对齐、行高一致、间距小"，不加约束会被整列并成
        一段，译文横跨多行盖掉每个单元格。

        右列刻意隔行留空：这样左列的 Row B / Row C 排序后相邻且左缘对齐，
        正好落进 merge_paragraphs 的合并判据。如果两列每行都填满，左右块
        交替出现，每块都在跟另一列的块比较、永远不对齐，这条保护测不出来。
        """
        blocks: list[TextBlock] = []
        y = 100
        for left, right in [("Row A", "X"), ("Row B", ""),
                            ("Row C", "X"), ("Row D", "")]:
            blocks.append(TextBlock(rect=(X_LEFT, y, W_LEFT, LH), text=left))
            if right:
                blocks.append(TextBlock(rect=(X_RIGHT, y, W_RIGHT, LH), text=right))
            y += PITCH
        self.assertEqual(len(detect_column_bands(blocks)), 1)   # 前提：列带被检出

        paras = merge_paragraphs(group_lines(blocks))
        self.assertEqual(len(paras), 6)
        self.assertTrue(all(p.meta.get("lines", 1) == 1 for p in paras))

    def test_full_width_paragraph_still_merges(self):
        """通栏正文横跨列带，不受表格保护影响，照常合并。"""
        paras = merge_paragraphs(group_lines(paragraph()))
        self.assertEqual(len(paras), 1)
        self.assertEqual(paras[0].meta.get("lines"), 6)

    def test_accepts_explicit_bands(self):
        blocks = table([("A", "B"), ("C", "D")])
        lines = group_lines(blocks)
        bands = detect_column_bands(lines)
        self.assertEqual(len(merge_paragraphs(lines, column_bands=bands)), 4)
        self.assertEqual(len(merge_paragraphs(lines, column_bands=[])), 4)


class TestOcrResplit(unittest.TestCase):
    """连框块重切。用桩替换 _detect，不加载真实模型。"""

    def _engine(self, detect):
        eng = OcrEngine.__new__(OcrEngine)      # 跳过 __init__，不建 ONNX 会话
        eng._detect = detect
        return eng

    def _blocks_with_merged_row(self) -> list[TextBlock]:
        blocks = table([("Web search", "DuckDuckGo answers"),
                        ("Calculator", "A recursive parser")])
        blocks.append(TextBlock(rect=(X_LEFT, 220, 820, LH),
                                text="Weather Real-time data"))
        return blocks

    def test_merged_block_is_split_by_band(self):
        seen: list[tuple] = []

        def detect(img, offset):
            seen.append((img.shape[:2], offset))
            x, y = offset
            if x < 200:
                return [TextBlock(rect=(x + 4, y, 240, LH), text="Weather, date and time")]
            return [TextBlock(rect=(x + 4, y, 150, LH), text="Real-time data")]

        eng = self._engine(detect)
        img = np.zeros((400, 1000, 3), np.uint8)
        out = eng._resplit_crossing(img, self._blocks_with_merged_row(), (0, 0))

        texts = [b.text for b in out]
        self.assertNotIn("Weather Real-time data", texts)
        self.assertIn("Weather, date and time", texts)
        self.assertIn("Real-time data", texts)
        self.assertEqual(len(out), 6)
        # 只对连框块那一行多跑两次 OCR，其余行不受影响
        self.assertEqual(len(seen), 2)
        self.assertEqual({o for _, o in seen}, {(X_LEFT, 220), (X_RIGHT, 220)})

    def test_original_kept_when_resplit_finds_nothing(self):
        """切开两半都没认出来时保留原块，宁可跨列也不丢内容。"""
        eng = self._engine(lambda img, offset: [])
        img = np.zeros((400, 1000, 3), np.uint8)
        out = eng._resplit_crossing(img, self._blocks_with_merged_row(), (0, 0))
        self.assertIn("Weather Real-time data", [b.text for b in out])
        self.assertEqual(len(out), 5)

    def test_no_band_means_no_extra_ocr(self):
        calls = []

        def detect(img, offset):
            calls.append(offset)
            return []

        eng = self._engine(detect)
        img = np.zeros((400, 1000, 3), np.uint8)
        blocks = paragraph()
        out = eng._resplit_crossing(img, blocks, (0, 0))
        self.assertEqual(out, blocks)
        self.assertEqual(calls, [])            # 普通段落一次 OCR 都不多跑

    def test_narrow_half_is_skipped(self):
        """切出来太窄的一半直接跳过，不送进 OCR。"""
        calls = []

        def detect(img, offset):
            calls.append(offset)
            return [TextBlock(rect=(offset[0], offset[1], 200, LH), text="x")]

        blocks = table([("A", "B"), ("C", "D")])
        # 连框块右边界 370，右半边只有 370-360=10px < 12
        blocks.append(TextBlock(rect=(X_LEFT, 220, 290, LH), text="merged"))
        eng = self._engine(detect)
        img = np.zeros((400, 1000, 3), np.uint8)
        eng._resplit_crossing(img, blocks, (0, 0))
        self.assertEqual(calls, [(X_LEFT, 220)])


class TestStaleRegions(unittest.TestCase):
    def _store_with_two_rows(self) -> RegionStore:
        st = RegionStore()
        blocks = [TextBlock(rect=(80, 100, 250, 28), text="Row A"),
                  TextBlock(rect=(80, 140, 250, 28), text="Row B")]
        for r in st.replace_rect(FULL, blocks, FRAME, full_frame=True):
            st.apply_translation(r.rid, r.rev, "旧译文")
        return st

    def test_full_frame_drops_unmatched_immediately(self):
        """全帧重读是几何权威：没匹配上就是已不在画面里，即使与新块相交。"""
        st = self._store_with_two_rows()
        new = [TextBlock(rect=(80, 130, 700, 70), text="A paragraph covering row B")]
        st.replace_rect(FULL, new, FRAME, full_frame=True)
        self.assertEqual([r.src for r in st.snapshot()],
                         ["A paragraph covering row B"])

    def test_partial_roi_removes_stale_within_two_rounds(self):
        """局部脏区里 stale 区域每次都计数，两轮内必撤，不会永久残留。"""
        st = self._store_with_two_rows()
        roi = (60, 120, 800, 120)
        new = [TextBlock(rect=(80, 130, 700, 70), text="A paragraph covering row B")]

        st.replace_rect(roi, new, FRAME, full_frame=False)
        self.assertIn("Row B", [r.src for r in st.snapshot()])

        st.replace_rect(roi, new, FRAME, full_frame=False)
        self.assertNotIn("Row B", [r.src for r in st.snapshot()])

    def test_stale_region_is_not_drawn(self):
        """stale = 该位置已有新内容、旧译文不该再显示。

        snapshot() 现在是拷贝（不暴露活对象），所以 stale 要经真实局部重读
        路径产生：只重读 Row B，Row A 未匹配 → 被标 stale。
        """
        st = self._store_with_two_rows()
        st.replace_rect((60, 90, 800, 120),
                        [TextBlock(rect=(80, 140, 250, 28), text="Row B")],
                        FRAME, full_frame=False)
        self.assertEqual([r.src for r in st.snapshot() if r.meta.get("stale")],
                         ["Row A"])

        class _Sink:
            items = None

            def emit(self, items):
                self.items = items

        class _FakePipe:
            store = st
            _dpr = 1.0
            items_ready = _Sink()

        pipe = _FakePipe()
        Pipeline._emit_items(pipe)
        drawn = [i.text for i in pipe.items_ready.items]
        self.assertEqual(drawn, ["旧译文"])

    def test_changed_text_clears_old_translation(self):
        """内容变了就撤下旧译文：rect 已换成新块的，旧文字不该继续显示。"""
        st = RegionStore()
        blk = TextBlock(rect=(80, 100, 250, 28), text="Row A")
        r = st.replace_rect(FULL, [blk], FRAME, full_frame=True)[0]
        st.apply_translation(r.rid, r.rev, "旧译文")

        pending = st.replace_rect(
            FULL, [TextBlock(rect=(80, 100, 250, 28), text="Row B")],
            FRAME, full_frame=True)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].tgt, "")
        self.assertEqual(pending[0].src, "Row B")

    def test_unchanged_text_keeps_translation(self):
        """文字没变只是位置微调时，译文保留（hover 防闪烁）。"""
        st = RegionStore()
        r = st.replace_rect(
            FULL, [TextBlock(rect=(80, 100, 250, 28), text="Row A")],
            FRAME, full_frame=True)[0]
        st.apply_translation(r.rid, r.rev, "旧译文")
        pending = st.replace_rect(
            FULL, [TextBlock(rect=(82, 102, 250, 28), text="Row A")],
            FRAME, full_frame=True)
        self.assertEqual(pending, [])
        self.assertEqual(st.snapshot()[0].tgt, "旧译文")


class TestOverlayOverlapGuard(unittest.TestCase):
    @staticmethod
    def _item(rid, rect, text, rev):
        return OverlayItem(rid=rid, rect=rect, text=text,
                           fg=(0, 0, 0), bg=(255, 255, 255), rev=rev)

    def test_overlapping_keeps_newer_rev(self):
        items = [self._item(1, (10, 10, 200, 30), "旧", 1),
                 self._item(2, (20, 12, 200, 30), "新", 2)]
        kept = _drop_overlapping(items)
        self.assertEqual([i.text for i in kept], ["新"])

    def test_overlapping_keeps_larger_when_same_rev(self):
        items = [self._item(1, (10, 10, 100, 30), "小", 0),
                 self._item(2, (10, 10, 300, 30), "大", 0)]
        kept = _drop_overlapping(items)
        self.assertEqual([i.text for i in kept], ["大"])

    def test_non_overlapping_all_kept(self):
        items = [self._item(1, (10, 10, 200, 30), "一", 0),
                 self._item(2, (10, 100, 200, 30), "二", 0),
                 self._item(3, (300, 10, 200, 30), "三", 0)]
        self.assertEqual(len(_drop_overlapping(items)), 3)

    def test_tiny_touch_is_tolerated(self):
        """重叠面积占比低于阈值时两条都保留（抗锯齿边缘、底衬外扩）。"""
        items = [self._item(1, (10, 10, 200, 30), "一", 0),
                 self._item(2, (10, 38, 200, 30), "二", 0)]   # 纵向仅重叠 2px
        self.assertEqual(len(_drop_overlapping(items)), 2)

    def test_single_item_unchanged(self):
        items = [self._item(1, (10, 10, 200, 30), "一", 0)]
        self.assertEqual(_drop_overlapping(items), items)


if __name__ == "__main__":
    unittest.main()
