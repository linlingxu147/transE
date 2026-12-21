"""会话式按需启动回归测试。

打开软件只做界面：不预热 OCR、不加载模型、不启动翻译膜/监督/事件通道；
选引擎只保存选择；点「开始翻译」才加载所选引擎并启动对应链路；
停止默认卸载模型释放资源，勾选「停止后保留模型」才常驻。
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import main as main_mod  # noqa: E402
from app.ui_kit import apply as apply_theme  # noqa: E402


def _spec(mid: str, name: str):
    return SimpleNamespace(
        id=mid, name=name, installed=True, builtin=False, kind="nmt",
        runtime="llama_server", src="en", tgt="zh", size_mb=100,
        quality=1.0, speed=1.0,
    )


class _FakeEngine:
    def __init__(self, name="fake-engine"):
        self.name = name
        self.backend = "cuda"
        self.closed = False

    def close(self):
        self.closed = True


class TestLazySessionStart(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app)

    def setUp(self):
        self._patches = []
        self.windows = []
        self.load_calls: list[str] = []
        self.warm_calls = 0
        self.specs = {
            "fake-1": _spec("fake-1", "Fake One"),
            "fake-2": _spec("fake-2", "Fake Two"),
        }
        base_cfg = main_mod.load_config()
        base_cfg.update({
            "bridge_enabled": False,
            "llm_enabled": False,
            "start_in_mini": False,
            "mini_x": None,
            "mini_y": None,
            "mini_edge": "",
            "mini_state": "float",
            "mini_pin": False,
            "local_model": "fake-1",
            "live_mode": "continuous",
            "peek_enabled": False,
            "learning_enabled": False,
            "supervisor_enabled": False,
            "keep_model_on_stop": False,
        })
        self.cfg = base_cfg
        self._patch("app.main.load_config", lambda: dict(self.cfg))
        self._patch("app.main.save_config", self._save_cfg)

        def fake_warm():
            self.warm_calls += 1
        self._patch("app.main.warm_ocr", fake_warm)

        def fake_load(mgr, mid):
            self.load_calls.append(mid)
            with mgr._lock:
                mgr._gen += 1
                mgr._loading_id = mid
        self._patch("app.main.EngineManager.load_async", fake_load)
        self._patch("app.main.TranslateService.warm_multi", lambda self: None)
        self._patch("app.main.GlobalHotkey.register", lambda self, hid, mods, vk: True)
        self._patch("app.main.GlobalHotkey.unregister_all", lambda self: None)
        self._patch("app.main.by_id", lambda mid: self.specs.get(mid))
        self._patch("app.main.for_pair", lambda src, tgt: list(self.specs.values()))
        self._patch("app.main.screen_at_physical", lambda x, y: None)
        fake_window = SimpleNamespace(
            hwnd=4242, title="Demo Window", label="Demo Window",
            rect=(0, 0, 640, 360))
        self._patch("app.main.win32.list_windows", lambda **_: [fake_window])
        self._patch("app.main.win32.get_window_rect",
                    lambda hwnd: (0, 0, 640, 360))

    def tearDown(self):
        for win in self.windows:
            try:
                win._started = False
                win._starting = False
                win.mgr._engine = None
                win.mgr._spec = None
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
        # 隔离掉真正会起线程/弹全屏窗的组件，只观察调用
        win.pipeline.start = MagicMock()
        win.pipeline.stop = MagicMock()
        win.pipeline.set_target_lang = MagicMock()
        win.pipeline.set_scene = MagicMock()
        win.pipeline.trigger_once = MagicMock()
        win.pipeline.set_paused = MagicMock()
        win.overlay.show = MagicMock()
        win.overlay.raise_ = MagicMock()
        win.overlay.hide = MagicMock()
        win.overlay.clear_items = MagicMock()
        win.watcher.start = MagicMock()
        win.watcher.stop = MagicMock()
        win.peek.set_enabled = MagicMock()
        win.peek.set_learning = MagicMock()
        win.peek.set_live_armed = MagicMock()
        win.supervisor.set_enabled = MagicMock()
        return win

    def _simulate_loaded(self, win, mid="fake-1"):
        spec = self.specs[mid]
        eng = _FakeEngine()
        win.mgr._spec = spec
        win.mgr._engine = eng
        win.mgr._loading_id = None
        win.mgr._worker = None
        win.on_engine_loaded(eng.name, 500.0)
        return eng

    def test_startup_is_idle_and_selection_only_saves(self):
        self.cfg.update({"peek_enabled": True, "supervisor_enabled": True})
        win = self._make()
        self.assertEqual(self.load_calls, [])
        self.assertIsNone(win.mgr.engine)
        self.assertFalse(win._started)
        self.assertFalse(win._starting)
        self.assertFalse(win.peek._enabled)
        self.assertFalse(win.peek._live_armed)
        self.assertIn("点「开始翻译」时加载", win.engine_state.text())
        self.assertIn("待机", win.events_state.text())
        win.peek.set_enabled.assert_not_called()
        win.supervisor.set_enabled.assert_not_called()
        win.watcher.start.assert_not_called()

        # 下拉框改选只保存偏好，不加载新模型
        idx = win.engine_combo.findData("fake-2")
        self.assertGreaterEqual(idx, 0)
        win.engine_combo.setCurrentIndex(idx)
        self.assertEqual(self.cfg["local_model"], "fake-2")
        self.assertEqual(self.load_calls, [])
        self.assertIsNone(win.mgr.engine)
        self.assertIn("Fake Two", win.engine_state.text())
        self.assertIn("点「开始翻译」时加载", win.engine_state.text())

    def test_switch_while_idle_unloads_old_without_loading_new(self):
        win = self._make()
        old = _FakeEngine("old")
        win.mgr._spec = self.specs["fake-1"]
        win.mgr._engine = old
        win.on_engine_requested("fake-2")
        self.assertTrue(old.closed)
        self.assertIsNone(win.mgr.engine)
        self.assertEqual(self.load_calls, [])
        self.assertEqual(self.cfg["local_model"], "fake-2")
        self.assertIn("Fake Two", win.engine_state.text())

    def test_start_loads_engine_then_starts_pipeline_and_screen_reading(self):
        self.cfg.update({"peek_enabled": True})
        win = self._make()
        win.on_start()
        self.assertEqual(self.load_calls, ["fake-1"])
        self.assertTrue(win._starting)
        self.assertFalse(win._started)
        win.pipeline.start.assert_not_called()
        win.peek.set_enabled.assert_not_called()
        self.assertFalse(win.start_btn.isEnabled())
        self.assertTrue(win.stop_btn.isEnabled())
        self.assertEqual(win.mini_start.text(), "准备中")
        self.assertIn("准备中", win.pill.text() if hasattr(win.pill, "text") else "准备中")
        self.assertEqual(self.warm_calls, 0)

        eng = self._simulate_loaded(win)
        self.assertFalse(win._starting)
        self.assertTrue(win._started)
        win.pipeline.start.assert_called_once()
        args, kwargs = win.pipeline.start.call_args
        self.assertEqual(args[0], 4242)
        self.assertFalse(kwargs.get("trigger_mode", False))
        self.assertIs(win.service.primary, eng)
        win.peek.set_enabled.assert_called_with(True)
        self.assertTrue(win.start_btn.isEnabled() is False)
        self.assertTrue(win.stop_btn.isEnabled())
        deadline = time.perf_counter() + 1.5
        while self.warm_calls == 0 and time.perf_counter() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(self.warm_calls, 1)

    def test_stop_during_start_cancels_and_unloads(self):
        win = self._make()
        win.on_start()
        self.assertTrue(win._starting)
        win.on_stop()
        self.assertFalse(win._starting)
        self.assertFalse(win._started)
        win.pipeline.start.assert_not_called()
        self.assertIsNone(win.mgr.loading_id)
        self.assertIsNone(win.mgr.engine)
        self.assertTrue(win.start_btn.isEnabled())
        self.assertFalse(win.stop_btn.isEnabled())
        self.assertIn("点「开始翻译」时加载", win.engine_state.text())

    def test_stop_unloads_by_default_and_keep_checkbox_keeps_model(self):
        win = self._make()
        win.on_start()
        eng = self._simulate_loaded(win)
        self.assertTrue(win._started)
        win.on_stop()
        self.assertTrue(eng.closed)
        self.assertIsNone(win.mgr.engine)
        self.assertFalse(win._started)
        self.assertIn("点「开始翻译」时加载", win.engine_state.text())

        # 勾选「停止后保留模型」：停止不卸载
        keep_eng = _FakeEngine("keep")
        win.mgr._spec = self.specs["fake-1"]
        win.mgr._engine = keep_eng
        win.mgr._loading_id = None
        win.mgr._worker = None
        win.on_engine_loaded("keep", 300.0)
        win.keep_model_check.setChecked(True)
        self.assertTrue(self.cfg["keep_model_on_stop"])
        win._started = True
        win.on_stop()
        self.assertFalse(keep_eng.closed)
        self.assertIs(win.mgr.engine, keep_eng)
        self.assertIs(win.service.primary, keep_eng)
        self.assertIn("就绪", win.engine_state.text())

    def test_trigger_mode_start_arms_only_after_ready(self):
        self.cfg["live_mode"] = "trigger"
        win = self._make()
        win.on_start()
        win.peek.set_live_armed.assert_not_called()
        self.assertTrue(win._starting)
        self._simulate_loaded(win)
        _, kwargs = win.pipeline.start.call_args
        self.assertTrue(kwargs.get("trigger_mode"))
        win.peek.set_live_armed.assert_called_with(True)
        win.overlay.show.assert_not_called()
        self.assertIn("按键待命", win.pill.text())

    def test_engine_manager_ensure_started_only_loads_once(self):
        from app.models.engine_manager import EngineManager

        mgr = EngineManager()
        mgr.set_load_provider(lambda: "fake-1")
        calls: list[str] = []

        def fake_load(mid):
            calls.append(mid)
            mgr._loading_id = mid
        mgr.load_async = fake_load
        with patch("app.models.engine_manager.by_id",
                   lambda mid: self.specs.get(mid)):
            self.assertTrue(mgr.ensure_started())
            self.assertTrue(mgr.ensure_started())
        self.assertEqual(calls, ["fake-1"])

        # 未下载 / 内置词表不触发加载
        mgr2 = EngineManager()
        mgr2.set_load_provider(lambda: "")
        mgr2.load_async = MagicMock()
        with patch("app.models.engine_manager.by_id",
                   lambda mid: self.specs.get(mid)):
            self.assertFalse(mgr2.ensure_started())
        mgr2.load_async.assert_not_called()

    def test_toggle_peek_and_supervisor_before_start_only_saves(self):
        win = self._make()
        win._toggle_peek(True)
        self.assertTrue(self.cfg["peek_enabled"])
        win.peek.set_enabled.assert_not_called()
        win._toggle_supervisor(True)
        self.assertTrue(self.cfg["supervisor_enabled"])
        win.supervisor.set_enabled.assert_not_called()
        win.watcher.start.assert_not_called()

        win._started = True
        win._toggle_peek(False)
        win.peek.set_enabled.assert_called_with(False)
        win._toggle_supervisor(False)
        win.supervisor.set_enabled.assert_called_with(False)


if __name__ == "__main__":
    unittest.main()