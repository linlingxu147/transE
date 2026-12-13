"""系统审核（2026-12）修复的回归测试。

覆盖：
  * WindowsOcr：close 后工作线程退出、WinRT 引擎在创建线程上释放、
    初始化超时不再泄漏线程、MTA 锚线程保活；
  * 物理/逻辑坐标：screen_at_physical 与 to_logical 按屏换算；
  * 悬停：UIA 读取线程先初始化 COM、慢读期间光标移开不再弹旧卡；
  * 单实例：探测超时不得拆掉活实例的监听端点；
  * 流水线：set_dpr 与 stats 环的 session 守卫。
全部不依赖真实窗口 / 模型 / 网络（offscreen）。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtNetwork import QLocalSocket  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win_ocr  # noqa: E402
from app.instance import SingleInstance  # noqa: E402
from app.pipeline import Pipeline  # noqa: E402
from app.uia_text import TextSnapshot, screen_at_physical, to_logical  # noqa: E402


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


class _FakeEngine:
    """记录析构线程：WinRT 对象必须在创建它的线程上释放。"""

    def __init__(self):
        self.created_on = threading.get_ident()
        self.deleted_on = None

    def __del__(self):
        self.deleted_on = threading.get_ident()


class TestWindowsOcrLifecycle(unittest.TestCase):
    def test_close_exits_worker_and_releases_engine_on_worker(self):
        import gc
        deleted = []

        class Eng:
            def __del__(self):
                deleted.append(threading.get_ident())

        # side_effect 每次新建：mock 的 return_value 会一直持有引擎引用，
        # 析构就落到主线程上，测不出真实的释放线程。
        with mock.patch.object(win_ocr.WindowsOcr, "_create_engine",
                               side_effect=lambda *a: (Eng(), "fake-lang")):
            o = win_ocr.WindowsOcr("en-US")
        worker = o._thread
        self.assertEqual(o.language, "fake-lang")
        o.close()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(o._engine)
        gc.collect()
        # WinRT 对象必须在创建它的线程上析构，否则进程退出段错误
        self.assertEqual(deleted, [worker.ident])

    def test_init_timeout_does_not_leak_thread(self):
        started = threading.Event()

        def slow_create(self):
            started.set()
            time.sleep(0.6)
            return _FakeEngine(), "fake-lang"

        with mock.patch.object(win_ocr, "INIT_TIMEOUT", 0.15), \
                mock.patch.object(win_ocr.WindowsOcr, "_create_engine",
                                  slow_create):
            with self.assertRaises(RuntimeError):
                win_ocr.WindowsOcr("en-US")
            self.assertTrue(started.wait(1.0))
            # 慢初始化完成后线程应自行退出，而不是永远停在 queue.get
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not any(t.name == "winocr" for t in threading.enumerate()):
                    break
                time.sleep(0.05)
            self.assertFalse(
                any(t.name == "winocr" for t in threading.enumerate()),
                "初始化超时后工作线程泄漏")

    def test_mta_anchor_started_once(self):
        with mock.patch.object(win_ocr.WindowsOcr, "_create_engine",
                               return_value=(_FakeEngine(), "fake-lang")):
            a = win_ocr.WindowsOcr("en-US")
            b = win_ocr.WindowsOcr("en-US")
        anchors = [t for t in threading.enumerate() if t.name == "winocr-mta"]
        self.assertEqual(len(anchors), 1)
        a.close()
        b.close()


class TestPhysicalLogical(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def test_round_trip_on_primary(self):
        scr = QGuiApplication.primaryScreen()
        g = scr.geometry()
        d = scr.devicePixelRatio()
        cx, cy = g.x() + g.width() // 2, g.y() + g.height() // 2
        px, py = int(cx * d), int(cy * d)
        self.assertIs(screen_at_physical(px, py), scr)
        lx, ly = to_logical(px, py)
        self.assertLessEqual(abs(lx - cx), 1)
        self.assertLessEqual(abs(ly - cy), 1)

    def test_bottom_right_physical_point_finds_screen(self):
        # 旧实现把物理点喂 screenAt：150% 屏右下角全部 miss。
        scr = QGuiApplication.primaryScreen()
        g = scr.geometry()
        d = scr.devicePixelRatio()
        px = int((g.x() + g.width()) * d) - 3
        py = int((g.y() + g.height()) * d) - 3
        self.assertIs(screen_at_physical(px, py), scr)

    def test_far_outside_falls_back_to_primary(self):
        self.assertIs(screen_at_physical(10 ** 7, 10 ** 7),
                      QGuiApplication.primaryScreen())
        self.assertIs(screen_at_physical(-10 ** 7, -10 ** 7),
                      QGuiApplication.primaryScreen())


class TestHoverWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def _hover(self):
        from app.hover import Hover
        h = Hover(SimpleNamespace(translate=lambda texts, tgt: texts),
                  SimpleNamespace(busy=False), lambda: "zh")
        return h

    def test_reader_thread_initializes_com_and_warms_on_worker(self):
        import uiautomation as auto
        h = self._hover()
        self.addCleanup(h.shutdown)
        calls = []
        real_init = auto.InitializeUIAutomationInCurrentThread

        def spy_init():
            calls.append(threading.current_thread().name)
            real_init()

        with mock.patch.object(auto, "InitializeUIAutomationInCurrentThread",
                               spy_init):
            h.set_enabled(True)
            deadline = time.monotonic() + 3.0
            while not (calls and h.reader._warmed) and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertIn("hover-uia", calls)
        self.assertTrue(h.reader._warmed)   # warm 已在工作线程完成

    def test_stale_snapshot_after_cursor_moved_is_dropped(self):
        from app import hover as hover_mod
        h = self._hover()
        self.addCleanup(h.shutdown)
        h.enabled = True
        shown = []
        h.card = SimpleNamespace(
            place_near=lambda *a: None,
            show_snapshot=lambda snap: shown.append(snap),
            show_noactivate=lambda: None,
            isVisible=lambda: False,
        )
        snap = TextSnapshot(text="Hello world", app="x", ms=1.0)
        with mock.patch.object(hover_mod, "physical_cursor",
                               return_value=(500, 500)):
            h._on_snapshot(100, 100, snap)     # 光标已移开 400px
        self.assertEqual(shown, [])
        with mock.patch.object(hover_mod, "physical_cursor",
                               return_value=(110, 105)):
            h._on_snapshot(100, 100, snap)     # 光标还在原地
        self.assertEqual(len(shown), 1)
        h.shutdown()

    def test_toggle_does_not_multiply_threads(self):
        h = self._hover()
        self.addCleanup(h.shutdown)
        for _ in range(4):
            h.set_enabled(True)
            h.set_enabled(False)
        h.set_enabled(True)
        names = [t.name for t in threading.enumerate()]
        self.assertEqual(names.count("hover-uia"), 1)
        self.assertEqual(names.count("hover-mt"), 1)
        h.shutdown()


class TestSingleInstanceNoSteal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def test_probe_timeout_must_not_steal_live_server(self):
        name = f"transE-test-{uuid.uuid4().hex}"
        first = SingleInstance(name)
        self.assertTrue(first.try_start())
        hits = []
        first.show_requested.connect(lambda: hits.append(1))

        # 第一次探测超时（首实例正忙），之后恢复正常
        orig_wait = QLocalSocket.waitForConnected
        state = {"n": 0}

        def flaky_wait(self, ms=30000):
            state["n"] += 1
            if state["n"] == 1:
                return False
            return orig_wait(self, ms)

        second = SingleInstance(name)
        with mock.patch.object(QLocalSocket, "waitForConnected", flaky_wait):
            got = second.try_start()
        QTest.qWait(300)
        self.assertFalse(got, "探测超时后不得把活实例的端点抢走")
        # 首次探测虽超时，连接可能已在服务端落地；重试再连一次会多唤醒一遍，
        # 露脸两次无害，这里只要求至少唤醒一次。
        self.assertGreaterEqual(len(hits), 1)
        second.close()
        first.close()


class TestPipelineDpr(unittest.TestCase):
    def test_set_dpr(self):
        p = Pipeline(cache=SimpleNamespace())
        p.set_dpr(2.0)
        self.assertEqual(p._dpr, 2.0)
        p.set_dpr(0)          # 非法值忽略
        self.assertEqual(p._dpr, 2.0)

    def test_stats_loop_exits_on_session_mismatch(self):
        p = Pipeline(cache=SimpleNamespace(hit_rate=0.0))
        p._running.set()
        t = threading.Thread(target=p._stats_loop, daemon=True)
        t.start()
        p._session += 1       # 新一轮 start：旧 stats 环必须退出
        t.join(1.5)
        self.assertFalse(t.is_alive())
        p._running.clear()


if __name__ == "__main__":
    unittest.main()