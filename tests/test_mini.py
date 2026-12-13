"""功能条：状态文案/错误通道、三形态藏窗还窗、位置与形态持久化。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QPoint, QRect, QSize, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import main as main_mod  # noqa: E402
from app.mini_state import (  # noqa: E402
    COLLAPSED, DOCKED, FLOAT, clamp_xy, default_xy, resolve_state,
)
from app.ui_kit import apply as apply_theme  # noqa: E402


class TestMiniStatePersistence(unittest.TestCase):

    def test_missing_position_defaults_bottom_right(self):
        screen = QRect(0, 0, 800, 600)
        size = QSize(300, 40)
        self.assertEqual(default_xy(size, screen), (476, 536))
        st = resolve_state({}, size, screen)
        self.assertEqual((st.x, st.y), (476, 536))
        self.assertEqual(st.edge, None)
        self.assertEqual(st.state, FLOAT)

    def test_saved_position_is_clamped(self):
        screen = QRect(0, 0, 800, 600)
        size = QSize(300, 40)
        self.assertEqual(clamp_xy(-100, 900, size, screen), (8, 552))
        st = resolve_state({"mini_x": 2000, "mini_y": -30}, size, screen)
        self.assertEqual((st.x, st.y), (492, 8))

    def test_inconsistent_dock_state_falls_back_float(self):
        screen = QRect(0, 0, 800, 600)
        size = QSize(300, 40)
        st = resolve_state({"mini_x": 100, "mini_y": 100,
                            "mini_edge": "right", "mini_state": FLOAT}, size, screen)
        self.assertEqual(st.state, FLOAT)
        self.assertIsNone(st.edge)

        st = resolve_state({"mini_x": 100, "mini_y": 100,
                            "mini_edge": "nope", "mini_state": COLLAPSED}, size, screen)
        self.assertEqual(st.state, FLOAT)

    def test_docked_and_pinned_roundtrip(self):
        screen = QRect(0, 0, 800, 600)
        size = QSize(300, 40)
        st = resolve_state({"mini_x": 500, "mini_y": 120,
                            "mini_edge": "right", "mini_state": DOCKED,
                            "mini_pin": True}, size, screen)
        self.assertEqual(st.edge, "right")
        self.assertEqual(st.state, DOCKED)
        self.assertTrue(st.pinned)


class TestMiniBar(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app)

    def setUp(self):
        self._patches = []
        self.cfg = main_mod.load_config()
        self.cfg.update({
            "bridge_enabled": False,
            "llm_enabled": False,
            "start_in_mini": False,
            "mini_x": None,
            "mini_y": None,
            "mini_edge": "",
            "mini_state": FLOAT,
            "mini_pin": False,
        })
        self.windows = []
        self._patch("app.main.load_config", lambda: dict(self.cfg))
        self._patch("app.main.save_config", self._save_cfg)
        self._patch("app.main.warm_ocr", lambda: None)
        self._patch("app.main.EngineManager.load_async", lambda self, mid: None)
        self._patch("app.main.TranslateService.warm_multi", lambda self: None)
        self._patch("app.main.GlobalHotkey.register", lambda self, hid, mods, vk: True)
        self._patch("app.main.GlobalHotkey.unregister_all", lambda self: None)
        self.fake_window = SimpleNamespace(
            hwnd=4242, title="Demo Window", label="Demo Window",
            rect=(0, 0, 640, 360))
        self._patch("app.main.win32.list_windows", lambda **_: [self.fake_window])
        self._patch("app.main.win32.get_window_rect", lambda hwnd: None)

    def tearDown(self):
        for win in self.windows:
            try:
                win.close()
            except Exception:
                pass
        self.app.processEvents()
        for p in reversed(self._patches):
            p.stop()

    def _patch(self, target, new):
        p = patch(target, new)
        p.start()
        self._patches.append(p)

    def _save_cfg(self, cfg):
        self.cfg = dict(cfg)

    def _make(self):
        win = main_mod.ControlPanel()
        self.windows.append(win)
        return win

    def test_width_and_idle_status(self):
        win = self._make()
        win.enter_mini()
        QTest.qWait(30)
        self.assertTrue(win.mini.isVisible())
        self.assertFalse(win.isVisible())
        self.assertLessEqual(win.mini.width(), 350)
        self.assertEqual(win.mini_stats.status_text(), "待机")
        self.assertEqual(win.mini_stats.target_text(), "Demo Window")
        self.assertFalse(win.mini_stats.error_clickable)

    def test_long_target_is_elided_but_tooltip_keeps_full(self):
        win = self._make()
        win.enter_mini()
        long = "一个非常非常长的目标窗口标题：浏览器里的某个标签页名称"
        win._target_title = long
        win._sync_mini_state()
        self.assertIn("…", win.mini_stats.target_lb.text())
        self.assertNotIn(long, win.mini_stats.target_lb.text())
        self.assertIn(long, win.mini_stats.toolTip())

    def test_running_and_paused_status(self):
        win = self._make()
        win.enter_mini()
        win._started = True
        win._regions = 12
        win._sync_buttons()
        win._sync_mini_state()
        self.assertIn("运行中", win.mini_stats.status_text())
        self.assertIn("12 处", win.mini_stats.status_text())
        self.assertIn("帧率", win.mini_stats.toolTip())

        win.pause_btn.setText("恢复")
        win._sync_buttons()
        win._sync_mini_state()
        self.assertIn("已暂停", win.mini_stats.status_text())

    def test_empty_target_shows_error_and_click_reveals_hint(self):
        win = self._make()
        win._windows.clear()
        win.window_combo.clear()
        win.enter_mini()
        win.on_start()
        self.assertEqual(win.mini_stats.state, "error")
        self.assertIn("窗口", win.mini_stats.status_text())
        self.assertEqual(win.mini_stats.target_text(), "点此选窗")
        self.assertTrue(win.mini_stats.error_clickable)
        self.assertFalse(win.hint.isHidden())
        self.assertIn("窗口", win.hint.text())

        QTest.mouseClick(win.mini_stats, Qt.LeftButton,
                         pos=QPoint(win.mini_stats.width() // 2, 8))
        QTest.qWait(30)
        self.assertTrue(win.isVisible())
        self.assertFalse(win.mini.isVisible())
        self.assertEqual(win.tabs.currentIndex(), win.tabs.index_of(win.live_page))
        self.assertTrue(win.hint.isVisible())

    def test_engine_failure_reaches_mini_and_loaded_clears(self):
        win = self._make()
        win.enter_mini()
        win.on_engine_failed("模型文件损坏")
        self.assertEqual(win.mini_stats.state, "error")
        self.assertIn("引擎", win.mini_stats.status_text())
        self.assertIn("模型文件损坏", win.mini_stats.toolTip())
        win.on_engine_loaded("demo", 0.2)
        self.assertNotEqual(win.mini_stats.state, "error")
        self.assertEqual(win.mini_stats.status_text(), "待机")

    def test_screenshot_hide_restore_all_forms(self):
        win = self._make()
        win.enter_mini()
        win.mini.move(300, 180)
        QTest.qWait(20)

        # 浮动
        win._hide_for_snip()
        self.assertFalse(win.isVisible())
        self.assertFalse(win.mini.isVisible())
        self.assertFalse(win.dock.bar.isVisible())
        win._restore_after_snip(True)
        QTest.qWait(20)
        self.assertTrue(win.mini.isVisible())
        self.assertEqual(win.dock.state(), FLOAT)

        # 收缩
        win.dock.dock("right")
        self.assertTrue(win.dock.bar.isVisible())
        win._hide_for_snip()
        self.assertFalse(win.dock.bar.isVisible())
        win._restore_after_snip(True)
        QTest.qWait(20)
        self.assertTrue(win.dock.bar.isVisible())
        self.assertEqual(win.dock.state(), COLLAPSED)
        self.assertEqual(win.dock.edge, "right")

        # 贴边展开
        win.dock.expand()
        QTest.qWait(180)
        win._hide_for_snip()
        self.assertFalse(win.mini.isVisible())
        win._restore_after_snip(True)
        QTest.qWait(20)
        self.assertTrue(win.mini.isVisible())
        self.assertEqual(win.dock.state(), DOCKED)
        self.assertEqual(win.dock.edge, "right")

    def test_docked_state_survives_full_roundtrip(self):
        win = self._make()
        win.enter_mini()
        win.dock.dock("right")
        win.dock.expand()
        QTest.qWait(180)
        win.enter_full()
        self.assertTrue(win.isVisible())
        self.assertFalse(win.mini.isVisible())
        self.assertEqual(win.dock.edge, "right")
        self.assertTrue(win.dock.expanded)

        win.enter_mini()
        QTest.qWait(20)
        self.assertTrue(win.mini.isVisible())
        self.assertFalse(win.dock.bar.isVisible())
        self.assertEqual(win.dock.state(), DOCKED)
        scr = QApplication.primaryScreen().availableGeometry()
        self.assertEqual(win.mini.x() + win.mini.width(), scr.right() + 1)

    def test_position_and_dock_persist_across_windows(self):
        win = self._make()
        win.enter_mini()
        win.dock.dock("right")
        win.dock.expand()
        QTest.qWait(180)
        win.dock.set_pinned(True)
        win._save_mini_state_now()
        saved = dict(self.cfg)
        self.assertEqual(saved["mini_edge"], "right")
        self.assertEqual(saved["mini_state"], DOCKED)
        self.assertTrue(saved["mini_pin"])

        win2 = self._make()
        self.assertEqual(win2.dock.edge, "right")
        self.assertEqual(win2.dock.state(), DOCKED)
        self.assertTrue(win2.dock.pinned)
        self.assertEqual(win2.mini.pos(),
                         QPoint(saved["mini_x"], saved["mini_y"]))

    def test_start_in_mini(self):
        self.cfg["start_in_mini"] = True
        win = self._make()
        self.assertTrue(win.start_mini_check.isChecked())
        win.start()
        QTest.qWait(30)
        self.assertTrue(win.mini.isVisible())
        self.assertFalse(win.isVisible())

    def test_reveal_from_mini_focuses_main_and_keeps_edge(self):
        win = self._make()
        win.enter_mini()
        win.dock.dock("right")
        QTest.qWait(30)
        self.assertTrue(win.mini.isVisible() or win.dock.bar.isVisible())

        win.reveal()
        QTest.qWait(30)
        self.assertTrue(win.isVisible())
        self.assertFalse(win.mini.isVisible())
        self.assertFalse(win.dock.bar.isVisible())
        self.assertEqual(win.dock.edge, "right")

    def test_invalid_target_refreshes_and_warns(self):
        win = self._make()
        win._windows = [SimpleNamespace(
            hwnd=999, title="Gone", label="Gone", rect=(0, 0, 320, 200))]
        win.window_combo.clear()
        win.window_combo.addItem("Gone")
        win.enter_mini()
        win.refresh_windows = lambda: (win._windows.clear(),
                                       win.window_combo.clear())
        win.on_start()
        self.assertEqual(win.mini_stats.state, "error")
        self.assertIn("目标", win.mini_stats.status_text())
        self.assertTrue(win.mini_stats.error_clickable)


if __name__ == "__main__":
    unittest.main()
