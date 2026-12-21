"""悬停取词状态机 + Lens 表格 / 通道策略的回归测试。

表格用例直接采用 lab/evidence/bench.json 里那张 6×6 虚构营收表：
RapidOCR 密车道 + 确定性网格当时是 36/36 全对，这里用同一批单元格文字
构造识别框，验证产品化后的几何重建（行聚类 / 左缘列聚类 / TSV / CSV）
没有回归，且不依赖模型、网络或真实窗口。
"""
from __future__ import annotations

import csv
import io
import os
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.hover import DwellTracker                        # noqa: E402
from app.lens import (                                    # noqa: E402
    fast_lane_empty, grid_rows, initial_channel, rows_to_csv, rows_to_md,
    rows_to_tsv,
)
from app.win_ocr import OcrLine                           # noqa: E402

GOLDEN = [
    ["Region", "Q1", "Q2", "Q3", "Q4", "FY total"],
    ["North America", "4.2M", "4.8M", "5.1M", "6.3M", "20.4M"],
    ["Europe", "3.1M", "3.4M", "3.9M", "4.4M", "14.8M"],
    ["Asia Pacific", "2.7M", "3.2M", "3.8M", "4.9M", "14.6M"],
    ["Latin America", "1.1M", "1.3M", "1.5M", "1.8M", "5.7M"],
    ["Total", "11.1M", "12.7M", "14.3M", "17.4M", "55.5M"],
]


def golden_boxes() -> list[tuple[str, int, int, int, int]]:
    """按 6 列 × 6 行的真实版面构造识别框（左缘对齐、行距一致）。"""
    boxes: list[tuple[str, int, int, int, int]] = []
    col_x = (40, 234, 328, 422, 516, 610)
    for r, row in enumerate(GOLDEN):
        for c, text in enumerate(row):
            boxes.append((text, col_x[c], 30 + r * 44, 70, 34))
    return boxes


class TestDwellTracker(unittest.TestCase):
    def test_waits_full_dwell(self):
        t = DwellTracker(dwell_ms=250)
        self.assertFalse(t.tick(100, 100, 0.0))
        self.assertFalse(t.tick(100, 100, 0.249))
        self.assertTrue(t.tick(100, 100, 0.250))

    def test_one_trigger_per_rest(self):
        t = DwellTracker(dwell_ms=250)
        t.tick(100, 100, 0.0)
        self.assertTrue(t.tick(100, 100, 0.30))
        self.assertFalse(t.tick(100, 100, 0.90))

    def test_move_resets_dwell(self):
        t = DwellTracker(dwell_ms=250)
        t.tick(100, 100, 0.0)
        self.assertFalse(t.tick(102, 100, 0.20))   # 一动就重新计时
        self.assertTrue(t.tick(102, 100, 0.45))

    def test_retrigger_after_leaving_cell(self):
        t = DwellTracker(dwell_ms=250)
        t.tick(100, 100, 0.0)
        self.assertTrue(t.tick(100, 100, 0.30))
        self.assertFalse(t.tick(130, 100, 0.40))   # 移出 6px 网格
        self.assertTrue(t.tick(130, 100, 0.70))

    def test_reset_clears_state(self):
        t = DwellTracker(dwell_ms=250)
        t.tick(100, 100, 0.0)
        self.assertTrue(t.tick(100, 100, 0.30))
        t.reset()
        self.assertFalse(t.tick(100, 100, 0.60))
        self.assertTrue(t.tick(100, 100, 0.90))


class TestLensGridGolden(unittest.TestCase):
    def test_36_cells_reconstructed(self):
        rows = grid_rows(golden_boxes())
        self.assertEqual(rows, GOLDEN)
        self.assertEqual(sum(len(r) for r in rows), 36)

    def test_markdown_keeps_separator_row(self):
        md = rows_to_md(grid_rows(golden_boxes()))
        lines = md.splitlines()
        self.assertEqual(len(lines), 7)
        self.assertEqual(lines[1], "|" + "|".join([" --- "] * 6) + "|")
        self.assertIn("| North America | 4.2M |", md)

    def test_tsv_round_trip(self):
        tsv = rows_to_tsv(grid_rows(golden_boxes()))
        parsed = [line.split("\t") for line in tsv.splitlines()]
        self.assertEqual(parsed, GOLDEN)

    def test_csv_round_trip(self):
        text = rows_to_csv(grid_rows(golden_boxes()))
        self.assertTrue(text.endswith("\r\n"))
        self.assertEqual(list(csv.reader(io.StringIO(text))), GOLDEN)

    def test_single_row_is_not_a_table(self):
        self.assertEqual(grid_rows(golden_boxes()[:6]), [])

    def test_single_column_is_not_a_table(self):
        boxes = [("only", 40, 30 + i * 44, 120, 34) for i in range(3)]
        self.assertEqual(grid_rows(boxes), [])

    def test_two_columns_two_rows(self):
        boxes = [("A", 10, 10, 40, 20), ("B", 300, 10, 40, 20),
                 ("C", 10, 50, 40, 20), ("D", 300, 50, 40, 20)]
        self.assertEqual(grid_rows(boxes), [["A", "B"], ["C", "D"]])


class TestCaptureImage(unittest.TestCase):
    """框选图直接从冻结底图裁剪，交给 OCR 前必须转成连续 BGRA。"""

    def test_qimage_to_bgra(self):
        from PySide6.QtGui import QImage
        from app.lens import qimage_bgra
        img = QImage(4, 3, QImage.Format.Format_RGB32)
        img.fill(0x11223344)          # 0xAARRGGBB：RGB = 22 33 44
        arr = qimage_bgra(img)
        self.assertEqual(arr.shape, (3, 4, 4))
        self.assertEqual(arr.dtype.name, "uint8")
        self.assertEqual(tuple(arr[0, 0]), (0x44, 0x33, 0x22, 0xFF))

    def test_qimage_with_row_padding(self):
        from PySide6.QtGui import QImage
        from app.lens import qimage_bgra
        img = QImage(3, 2, QImage.Format.Format_ARGB32)
        img.fill(0xFF010203)
        arr = qimage_bgra(img)
        self.assertEqual(arr.shape, (2, 3, 4))
        self.assertTrue(arr.flags["C_CONTIGUOUS"])


class TestChannelPolicy(unittest.TestCase):
    def test_table_uses_dense_lane(self):
        self.assertEqual(initial_channel("table"), "dense")

    def test_translate_and_inplace_start_fast(self):
        self.assertEqual(initial_channel("translate"), "fast")
        self.assertEqual(initial_channel("inplace"), "fast")

    def test_fast_lane_empty(self):
        line = OcrLine("hello", (0, 0, 50, 12))
        self.assertTrue(fast_lane_empty([], ""))
        self.assertTrue(fast_lane_empty([], "text"))
        self.assertFalse(fast_lane_empty([line], "hello"))


class TestInplaceRender(unittest.TestCase):
    """原位翻译：在选区底图副本上把原文换成译文，长宽不变、块外不动。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _canvas():
        arr = np.full((80, 240, 4), 245, np.uint8)
        arr[:, :, 3] = 255
        arr[24:52:4, 20:220, :3] = 30      # 四条深色“文字”横纹
        return arr

    def test_explain_removed_and_inplace_registered(self):
        from app.lens import MODES
        modes = dict(MODES)
        self.assertNotIn("explain", modes)
        self.assertEqual(modes.get("inplace"), "原位翻译")

    def test_render_replaces_text_and_keeps_outside_pixels(self):
        from app.lens import qimage_bgra, render_inplace
        from app.vision import TextBlock
        arr = self._canvas()
        blk = TextBlock(rect=(12, 16, 216, 48), text="Hello world")
        img, drawn = render_inplace(arr, [blk], ["你好世界"])
        self.assertEqual(drawn, 1)
        self.assertEqual((img.width(), img.height()), (240, 80))
        out = qimage_bgra(img)
        self.assertFalse(np.array_equal(out[16:64, 12:228, :3],
                                        arr[16:64, 12:228, :3]),
                         "块内像素应被底衬/译文改写")
        self.assertTrue(np.array_equal(out[70:, :, :3], arr[70:, :, :3]),
                        "块外底部像素不应被改动")
        self.assertTrue(np.array_equal(out[:, 236:, :3], arr[:, 236:, :3]),
                        "块外右侧像素不应被改动")

    def test_same_text_or_empty_translation_is_skipped(self):
        from app.lens import qimage_bgra, render_inplace
        from app.vision import TextBlock
        arr = self._canvas()
        blk = TextBlock(rect=(12, 16, 216, 48), text="Hello")
        img, drawn = render_inplace(arr, [blk], ["Hello"])
        self.assertEqual(drawn, 0)
        self.assertTrue(np.array_equal(qimage_bgra(img)[:, :, :3], arr[:, :, :3]))
        _img2, drawn2 = render_inplace(arr, [blk], ["   "])
        self.assertEqual(drawn2, 0)


if __name__ == "__main__":
    unittest.main()
