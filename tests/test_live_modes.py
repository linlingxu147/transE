"""翻译膜按需显示 + 实时按键触发模式回归测试。

背景：
1. 翻译膜以前一勾选就常驻一个全屏置顶透明窗，并且装着全局键盘钩子；
   改引擎/切窗时容易掉帧卡顿。现在膜只在有译文/学习模式时 show，松手淡出后 hide；
   普通键盘触发改成 25ms 轮询 GetAsyncKeyState，不再装低层键盘钩子。
2. 实时页新增「按键触发」模式：平时不抓屏，按住触发键才抓一帧整帧重读，松开隐藏。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class TestMembraneLazyShow(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_enabled_does_not_show_fullscreen_membrane_until_content(self):
        from app.overlay import OverlayItem
        from app.peek import PeekController, PeekRegion

        class Dummy:
            pass

        ctrl = PeekController(Dummy(), lambda: "zh")
        try:
            ctrl.set_enabled(True)
            # 勾选翻译膜不再立刻 show 全屏置顶透明窗，也不装键盘钩子
            self.assertFalse(ctrl.mem.isVisible())
            self.assertIsNone(ctrl._hook)
            self.assertIsNone(ctrl._mouse_hook)
            self.assertTrue(ctrl._key_timer.isActive())

            item = OverlayItem(rid=1, rect=(0, 0, 30, 14), text="译文",
                               fg=(20, 20, 20), bg=(255, 255, 255), rev=1)
            ctrl._holding = True
            ctrl._on_partial([PeekRegion(item=item, src="hello")])
            self.assertTrue(ctrl.mem.isVisible())

            ctrl._release()
            ctrl.mem._last = time.perf_counter() - 1.0
            ctrl.mem._step()
            self.assertFalse(ctrl.mem.isVisible())
            self.assertFalse(ctrl.mem._timer.isActive())
        finally:
            ctrl.shutdown()

    def test_key_trigger_uses_polling_not_keyboard_hook(self):
        from app.peek import PeekController

        class Dummy:
            pass

        ctrl = PeekController(Dummy(), lambda: "zh")
        state = {"down": False}
        pressed: list[int] = []
        released: list[int] = []
        try:
            ctrl.live_pressed.connect(lambda: pressed.append(1))
            ctrl.live_released.connect(lambda: released.append(1))
            with mock.patch("app.peek.key_down",
                            side_effect=lambda vk: vk == 0xA3 and state["down"]):
                ctrl.set_live_armed(True)
                self.assertIsNone(ctrl._hook)
                self.assertTrue(ctrl._key_timer.isActive())

                ctrl._poll_key()
                self.assertEqual(pressed, [])
                state["down"] = True
                ctrl._poll_key()
                ctrl._poll_key()          # 按住的重复杂，只发一次按下边沿
                self.assertEqual(pressed, [1])
                state["down"] = False
                ctrl._poll_key()
                self.assertEqual(released, [1])

                # 解除武装后，同样的触发键应回到翻译膜自己的按住/松开逻辑
                ctrl.set_live_armed(False)
                ctrl.set_enabled(True)
                with mock.patch.object(
                        ctrl, "_press",
                        side_effect=lambda: setattr(ctrl, "_holding", True)) as press, \
                        mock.patch.object(
                            ctrl, "_release",
                            side_effect=lambda: setattr(ctrl, "_holding", False)) as release:
                    state["down"] = True
                    ctrl._poll_key()
                    self.assertEqual(press.call_count, 1)
                    state["down"] = False
                    ctrl._poll_key()
                    self.assertEqual(release.call_count, 1)
                self.assertEqual(pressed, [1])
                self.assertEqual(released, [1])
        finally:
            ctrl.shutdown()


class TestConfigMigration(unittest.TestCase):

    def test_old_config_default_membrane_turns_off_once(self):
        from app import main as main_mod

        old_path = main_mod.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            p.write_text('{"peek_enabled": true, "learning_enabled": false, "local_model": "x"}',
                         encoding="utf-8")
            main_mod.CONFIG_PATH = p
            try:
                cfg = main_mod.load_config()
            finally:
                main_mod.CONFIG_PATH = old_path
        self.assertFalse(cfg["peek_enabled"])
        self.assertEqual(cfg["config_version"], 2)
        self.assertEqual(cfg["live_mode"], "continuous")

    def test_learning_mode_keeps_membrane_migrated_on(self):
        from app import main as main_mod

        old_path = main_mod.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            p.write_text('{"peek_enabled": true, "learning_enabled": true}',
                         encoding="utf-8")
            main_mod.CONFIG_PATH = p
            try:
                cfg = main_mod.load_config()
            finally:
                main_mod.CONFIG_PATH = old_path
        self.assertTrue(cfg["peek_enabled"])
        self.assertEqual(cfg["config_version"], 2)


class TestLiveModeUI(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_mode_combo_updates_cfg_note_and_start_label(self):
        from PySide6.QtWidgets import QLabel, QPushButton
        from app.main import ControlPanel
        from app.ui_kit import ComboBox

        win = ControlPanel.__new__(ControlPanel)
        win.cfg = {"live_mode": "continuous",
                   "peek_trigger": {"kind": "key", "vk": 163}}
        win._started = False
        win._show_hint = lambda *a, **k: None
        win.live_mode_combo = ComboBox()
        win.live_mode_combo.addItem("连续实时（画面变化自动翻译）", "continuous")
        win.live_mode_combo.addItem("按键触发（按住触发键才读取翻译）", "trigger")
        win.live_mode_combo.currentIndexChanged.connect(win._toggle_live_mode)
        win.live_mode_note = QLabel()
        win.start_btn = QPushButton()
        win._sync_live_mode_ui()
        self.assertIn("画面一变", win.live_mode_note.text())
        self.assertEqual(win.start_btn.text(), "开始翻译")

        saved: list[dict] = []
        with mock.patch("app.main.save_config", lambda cfg: saved.append(dict(cfg))):
            win.live_mode_combo.setCurrentIndex(1)
            self.assertEqual(win.cfg["live_mode"], "trigger")
            self.assertEqual(saved[-1]["live_mode"], "trigger")
            self.assertIn("右 Ctrl", win.live_mode_note.text())
            self.assertEqual(win.start_btn.text(), "开始按键翻译")

            win.live_mode_combo.setCurrentIndex(0)
            self.assertEqual(win.cfg["live_mode"], "continuous")
            self.assertEqual(win.start_btn.text(), "开始翻译")


class TestPipelineTriggerMode(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_trigger_mode_waits_for_trigger_then_captures_one_frame(self):
        from app.pipeline import Pipeline

        calls = {"grab": 0}

        class FakeCap:
            def __init__(self, w, h, hwnd=None):
                self.width, self.height = w, h

            def grab(self, x, y):
                calls["grab"] += 1
                return np.zeros((self.height, self.width, 4), np.uint8)

            def close(self):
                pass

        class FakeEngine:
            def run(self, crop, offset=(0, 0)):
                return []

        class DummySvc:
            cache = types.SimpleNamespace(hit_rate=0.0)
            last_ms = 0.0
            last_engine = "stub"

        p = Pipeline(None, service=DummySvc())
        with mock.patch("app.pipeline.ScreenCapturer", FakeCap), \
                mock.patch("app.pipeline.get_window_rect", lambda hwnd: (0, 0, 64, 64)), \
                mock.patch("app.pipeline.OcrEngine", FakeEngine):
            p.start(hwnd=1, dpr=1.0, trigger_mode=True)
            try:
                time.sleep(0.35)
                self.assertEqual(calls["grab"], 0)       # 平时不轮询抓屏
                p.trigger_once()
                deadline = time.perf_counter() + 2.0
                while calls["grab"] == 0 and time.perf_counter() < deadline:
                    time.sleep(0.02)
                self.assertGreaterEqual(calls["grab"], 1)
            finally:
                p.stop()

    def test_trigger_once_requires_trigger_mode(self):
        from app.pipeline import Pipeline

        class DummySvc:
            cache = types.SimpleNamespace(hit_rate=0.0)
            last_ms = 0.0
            last_engine = "stub"

        p = Pipeline(None, service=DummySvc())
        p._running.set()
        p._trigger_mode = False
        p.trigger_once()
        self.assertFalse(p._trigger_evt.is_set())
        p._trigger_mode = True
        p.trigger_once()
        self.assertTrue(p._trigger_evt.is_set())


if __name__ == "__main__":
    unittest.main()