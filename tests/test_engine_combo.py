"""实时页引擎下拉框：未下载模型只在模型页展示，不混进可用引擎列表。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _spec(mid: str, name: str, installed: bool):
    return SimpleNamespace(id=mid, name=name, installed=installed, builtin=False)


class TestEngineComboFilter(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _panel(self, active_id: str):
        from app.main import ControlPanel
        from app.ui_kit import ComboBox

        win = ControlPanel.__new__(ControlPanel)
        win.engine_combo = ComboBox()
        win.cfg = {"source_lang": "en", "target_lang": "zh",
                   "local_model": active_id}
        win.mgr = SimpleNamespace(spec=SimpleNamespace(id=active_id) if active_id else None)
        return win

    def test_uninstalled_candidates_are_hidden(self):
        specs = [
            _spec("opus-int8", "OPUS-MT 英→中 int8", False),
            _spec("opus-fp32", "OPUS-MT 英→中 fp32", False),
            _spec("nllb", "NLLB-200 600M int8（多语）", True),
            _spec("hymt3-1.8b-q4", "Hy-MT3 1.8B Q4", True),
        ]
        win = self._panel("hymt3-1.8b-q4")
        with mock.patch("app.main.for_pair", lambda s, t: specs):
            win.refresh_engine_combo()
        datas = [win.engine_combo.itemData(i) for i in range(win.engine_combo.count())]
        texts = [win.engine_combo.itemText(i) for i in range(win.engine_combo.count())]
        self.assertEqual(datas, ["", "nllb", "hymt3-1.8b-q4"])
        self.assertNotIn("未下载", "".join(texts))
        self.assertEqual(win.engine_combo.findData("hymt3-1.8b-q4"), 2)

    def test_active_uninstalled_engine_stays_visible_with_mark(self):
        specs = [
            _spec("opus-int8", "OPUS-MT 英→中 int8", False),
            _spec("hymt3-1.8b-q4", "Hy-MT3 1.8B Q4", True),
        ]
        win = self._panel("opus-int8")
        with mock.patch("app.main.for_pair", lambda s, t: specs):
            win.refresh_engine_combo()
        datas = [win.engine_combo.itemData(i) for i in range(win.engine_combo.count())]
        texts = [win.engine_combo.itemText(i) for i in range(win.engine_combo.count())]
        self.assertEqual(datas, ["", "opus-int8", "hymt3-1.8b-q4"])
        idx = win.engine_combo.findData("opus-int8")
        self.assertIn("未下载", texts[idx])


if __name__ == "__main__":
    unittest.main()