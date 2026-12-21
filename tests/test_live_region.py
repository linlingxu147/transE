"""实时页框选翻译区域：区域数据校验、持久化、失效降级与选择回调。

不构造完整 ControlPanel（会拉 tray / 全局热键 / 声纹预热），
用 __new__ 造一个只带必要字段的实例，专测纯逻辑。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import win32  # noqa: E402
from app.main import MIN_LIVE_REGION, ControlPanel  # noqa: E402

MONITOR = (0, 0, 1920, 1080)


def _bare_panel() -> ControlPanel:
    win = ControlPanel.__new__(ControlPanel)
    win.cfg = {"live_region": None, "live_region_on": False, "target_lang": "zh"}
    win._live_region = None
    win._region_on = False
    win._region_pick = None
    win._region_resume = False
    win._run_region = None
    win._region_frame = None
    win._started = False
    win._show_hint = lambda *a, **k: None
    win._sync_region_ui = lambda: None
    win._sync_target = lambda: None
    win._sync_tray_menu = lambda: None
    win._show_region_frame = lambda: None
    win._hide_region_frame = lambda: None
    win._restore_after_snip = lambda *a, **k: None
    return win


class TestRegionHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._orig_monitor = win32.monitor_rect_at
        win32.monitor_rect_at = lambda x, y: MONITOR
        self.win = _bare_panel()

    def tearDown(self):
        win32.monitor_rect_at = self._orig_monitor

    def test_clean_region_accepts_lists_and_rejects_junk(self):
        self.assertEqual(self.win._clean_region([1, 2, 3, 4]), (1, 2, 3, 4))
        self.assertEqual(self.win._clean_region(("10", "20", "300", "200")),
                         (10, 20, 300, 200))
        for junk in (None, [], [1, 2], [1, 2, 3, 4, 5], "1,2,3,4",
                     [1, 2, 3, "x"], {"x": 1}):
            self.assertIsNone(self.win._clean_region(junk), junk)

    def test_region_inside_monitor_is_ok(self):
        self.assertTrue(self.win._live_region_ok((100, 100, 800, 400)))
        # 贴着右下边缘也算在屏内
        self.assertTrue(self.win._live_region_ok((1920 - 300, 1080 - 200, 300, 200)))

    def test_region_rejects_small_and_cross_screen(self):
        self.assertFalse(self.win._live_region_ok(
            (100, 100, MIN_LIVE_REGION - 1, 200)))
        self.assertFalse(self.win._live_region_ok(
            (100, 100, 200, MIN_LIVE_REGION - 1)))
        # 右下角越界：跨到不存在的第二块屏
        self.assertFalse(self.win._live_region_ok((1800, 1000, 300, 200)))
        # 左侧越界
        self.assertFalse(self.win._live_region_ok((-20, 100, 300, 200)))
        # 区域中心不在任何显示器（monitor_rect_at 返回 None）
        win32.monitor_rect_at = lambda x, y: None
        self.assertFalse(self.win._live_region_ok((100, 100, 300, 200)))

    def test_load_region_drops_stale_and_writes_back(self):
        self.win.cfg["live_region"] = [5000, 5000, 300, 200]
        with mock.patch("app.main.save_config") as save:
            self.assertIsNone(self.win._load_live_region())
            save.assert_called_once()
        self.assertIsNone(self.win.cfg["live_region"])

    def test_load_region_keeps_valid(self):
        self.win.cfg["live_region"] = [120, 80, 640, 360]
        with mock.patch("app.main.save_config") as save:
            self.assertEqual(self.win._load_live_region(), (120, 80, 640, 360))
            save.assert_not_called()


class TestRegionPickFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._orig_monitor = win32.monitor_rect_at
        win32.monitor_rect_at = lambda x, y: MONITOR
        self.win = _bare_panel()

    def tearDown(self):
        win32.monitor_rect_at = self._orig_monitor

    def test_picked_region_saved_and_applied(self):
        calls = []
        self.win._show_hint = lambda *a, **k: calls.append(a)
        with mock.patch("app.main.save_config") as save:
            self.win._on_region_picked(QRect(200, 120, 800, 300), QRect())
            save.assert_called_once()
        self.assertEqual(self.win._live_region, (200, 120, 800, 300))
        self.assertEqual(self.win.cfg["live_region"], [200, 120, 800, 300])
        self.assertTrue(any("800×300" in str(c) for c in calls))

    def test_picked_cross_screen_rejected(self):
        with mock.patch("app.main.save_config") as save:
            self.win._on_region_picked(QRect(1800, 1000, 400, 300), QRect())
            save.assert_not_called()
        self.assertIsNone(self.win._live_region)
        self.assertIsNone(self.win.cfg["live_region"])

    def test_cancel_keeps_previous_region(self):
        self.win._live_region = (100, 100, 400, 200)
        self.win._on_region_cancelled()
        self.assertEqual(self.win._live_region, (100, 100, 400, 200))

    def test_clear_region_writes_null(self):
        self.win._live_region = (100, 100, 400, 200)
        self.win._region_on = True
        self.win.cfg["live_region"] = [100, 100, 400, 200]
        self.win.cfg["live_region_on"] = True
        self.win._started = False
        with mock.patch("app.main.save_config") as save:
            self.win._clear_live_region()
            save.assert_called_once()
        self.assertIsNone(self.win._live_region)
        self.assertIsNone(self.win.cfg["live_region"])
        self.assertFalse(self.win._region_on)


class TestRegionToggle(unittest.TestCase):
    """开/关区域模式：开关状态要写回配置，关掉得把翻译停下来。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._orig_monitor = win32.monitor_rect_at
        win32.monitor_rect_at = lambda x, y: MONITOR
        self.win = _bare_panel()
        self.shown = []
        self.win._show_region_frame = lambda: self.shown.append(1)
        self.win._hide_region_frame = lambda: self.shown.append(0)

    def tearDown(self):
        win32.monitor_rect_at = self._orig_monitor

    def test_active_needs_both_flag_and_region(self):
        self.win._live_region = (10, 10, 400, 200)
        self.assertFalse(self.win._region_active())
        self.win._region_on = True
        self.assertTrue(self.win._region_active())
        self.win._live_region = None
        self.assertFalse(self.win._region_active())

    def test_turn_on_shows_frame_and_saves(self):
        self.win._live_region = (10, 10, 400, 200)
        with mock.patch("app.main.save_config") as save:
            self.win._toggle_region(True)
            save.assert_called_once()
        self.assertTrue(self.win._region_on)
        self.assertTrue(self.win.cfg["live_region_on"])
        self.assertEqual(self.shown, [1])

    def test_turn_off_hides_frame_and_stops(self):
        self.win._live_region = (10, 10, 400, 200)
        self.win._region_on = True
        self.win._started = True
        self.win._run_region = (10, 10, 400, 200)
        stopped = []
        self.win.on_stop = lambda: stopped.append(1)
        with mock.patch("app.main.save_config"):
            self.win._toggle_region(False)
        self.assertFalse(self.win._region_on)
        self.assertFalse(self.win.cfg["live_region_on"])
        self.assertEqual(stopped, [1], "区域模式关掉时必须停翻译")
        self.assertEqual(self.shown, [0])

    def test_turn_on_without_region_goes_picking(self):
        picked = []
        self.win._pick_live_region = lambda: picked.append(1)
        with mock.patch("app.main.save_config") as save:
            self.win._toggle_region(True)
            save.assert_not_called()
        self.assertEqual(picked, [1])
        self.assertFalse(self.win._region_on, "还没框选，不能算开启")


class TestRegionGeometry(unittest.TestCase):
    """逻辑 ↔ 物理换算必须和覆盖层一套算法，否则框和译文差一段。"""

    class _Scr:
        def __init__(self, dpr):
            self._dpr = dpr

        def devicePixelRatio(self):
            return self._dpr

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.win = _bare_panel()

    def test_logical_to_physical_uses_screen_dpr(self):
        with mock.patch("app.main.QGuiApplication") as gui:
            gui.screenAt.return_value = self._Scr(1.5)
            self.assertEqual(self.win._physical_from_logical(QRect(100, 80, 400, 200)),
                             (150, 120, 600, 300))

    def test_physical_to_logical_is_inverse(self):
        with mock.patch("app.main.screen_at_physical",
                        return_value=self._Scr(1.5)):
            self.assertEqual(self.win._region_logical((150, 120, 600, 300)),
                             QRect(100, 80, 400, 200))

    def test_no_screen_falls_back_to_dpr_one(self):
        with mock.patch("app.main.QGuiApplication") as gui:
            gui.screenAt.return_value = None
            self.assertEqual(self.win._physical_from_logical(QRect(10, 20, 30, 40)),
                             (10, 20, 30, 40))


class TestRegionFrame(unittest.TestCase):
    """框的命中区与拖动状态机：边能缩、标签能移、中间必须穿透。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from app.frame import TOP, RegionFrame

        self.TOP = TOP
        self.f = RegionFrame()
        self.f.set_box_rect(QRect(400, 300, 800, 400))

    def test_geometry_keeps_chip_space_above_box(self):
        g = self.f.geometry()
        self.assertEqual((g.x(), g.y() + self.TOP, g.width(), g.height() - self.TOP),
                         (400, 300, 800, 400))

    def test_hit_maps_edges_corners_chip_and_hole(self):
        top, bottom = self.TOP, self.TOP + 400
        self.assertEqual(self.f._hit(QPoint(400, top + 200)), "")      # 中间穿透
        self.assertEqual(self.f._hit(QPoint(2, top + 200)), "l")
        self.assertEqual(self.f._hit(QPoint(797, top + 200)), "r")
        self.assertEqual(self.f._hit(QPoint(400, top + 1)), "t")
        self.assertEqual(self.f._hit(QPoint(400, bottom - 1)), "b")
        self.assertEqual(self.f._hit(QPoint(2, top + 1)), "tl")
        self.assertEqual(self.f._hit(QPoint(797, bottom - 1)), "br")
        self.assertEqual(self.f._hit(QPoint(797, top + 1)), "tr")
        self.assertEqual(self.f._hit(QPoint(2, bottom - 1)), "bl")
        chip = self.f._chip_in_local()
        self.assertEqual(self.f._hit(chip.center()), "chip")
        self.assertEqual(self.f._hit(self.f._close_local().center()), "close")

    def test_drag_left_edge_changes_only_left(self):
        self.f._drag, self.f._press = "l", QPoint(400, 500)
        self.f._box0 = QRect(self.f._box)
        self.f._drag_to(-50, 0)
        self.assertEqual(self.f.box_rect(), QRect(350, 300, 850, 400))

    def test_drag_corner_resizes_both_axes(self):
        self.f._drag = "br"
        self.f._box0 = QRect(self.f._box)
        self.f._drag_to(60, 40)
        self.assertEqual(self.f.box_rect(), QRect(400, 300, 860, 440))

    def test_drag_chip_moves_whole_box(self):
        self.f._drag = "move"
        self.f._box0 = QRect(self.f._box)
        self.f._drag_to(30, -20)
        self.assertEqual(self.f.box_rect(), QRect(430, 280, 800, 400))

    def test_min_size_is_respected(self):
        from app.frame import MIN_H, MIN_W

        self.f._drag = "l"
        self.f._box0 = QRect(self.f._box)
        self.f._drag_to(5000, 0)
        self.assertEqual(self.f.box_rect().width(), MIN_W)
        self.f._drag = "t"
        self.f._box0 = QRect(self.f._box)
        self.f._drag_to(0, 5000)
        self.assertEqual(self.f.box_rect().height(), MIN_H)

    def test_release_commits_new_rect(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        got = []
        self.f.committed.connect(got.append)
        top = self.TOP
        press = QMouseEvent(QEvent.MouseButtonPress, QPointF(2, top + 100),
                            QPointF(402, 400), Qt.LeftButton, Qt.LeftButton,
                            Qt.NoModifier)
        self.f.mousePressEvent(press)
        self.assertEqual(self.f._drag, "l")
        move = QMouseEvent(QEvent.MouseMove, QPointF(2, top + 100),
                           QPointF(352, 400), Qt.NoButton, Qt.LeftButton,
                           Qt.NoModifier)
        self.f.mouseMoveEvent(move)
        release = QMouseEvent(QEvent.MouseButtonRelease, QPointF(2, top + 100),
                              QPointF(352, 400), Qt.LeftButton, Qt.NoButton,
                              Qt.NoModifier)
        self.f.mouseReleaseEvent(release)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0], QRect(350, 300, 850, 400))

    def test_click_without_move_does_not_commit(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        got = []
        self.f.committed.connect(got.append)
        press = QMouseEvent(QEvent.MouseButtonPress, QPointF(2, self.TOP + 100),
                            QPointF(402, 400), Qt.LeftButton, Qt.LeftButton,
                            Qt.NoModifier)
        self.f.mousePressEvent(press)
        release = QMouseEvent(QEvent.MouseButtonRelease, QPointF(2, self.TOP + 100),
                              QPointF(402, 400), Qt.LeftButton, Qt.NoButton,
                              Qt.NoModifier)
        self.f.mouseReleaseEvent(release)
        self.assertEqual(got, [])

    def test_close_cell_requests_close(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        hits = []
        self.f.close_requested.connect(lambda: hits.append(1))
        c = self.f._close_local().center()
        g = self.f.mapToGlobal(c)
        press = QMouseEvent(QEvent.MouseButtonPress, QPointF(c),
                            QPointF(g), Qt.LeftButton, Qt.LeftButton,
                            Qt.NoModifier)
        self.f.mousePressEvent(press)
        release = QMouseEvent(QEvent.MouseButtonRelease, QPointF(c),
                              QPointF(g), Qt.LeftButton, Qt.NoButton,
                              Qt.NoModifier)
        self.f.mouseReleaseEvent(release)
        self.assertEqual(hits, [1])


class TestFrameCommit(unittest.TestCase):
    """框拖完回主窗：落屏校验、写盘、运行中热更新流水线。"""

    class _Frame:
        def __init__(self):
            self.boxes = []

        def set_box_rect(self, rect):
            self.boxes.append(QRect(rect))

        def raise_(self):
            pass

    class _Overlay:
        def __init__(self):
            self.geo = []

        def setGeometry(self, rect):  # noqa: N802
            self.geo.append(QRect(rect))

        def raise_(self):
            pass

    class _Pipeline:
        def __init__(self):
            self.regions = []

        def set_region(self, region):
            self.regions.append(region)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._orig_monitor = win32.monitor_rect_at
        win32.monitor_rect_at = lambda x, y: MONITOR
        self.win = _bare_panel()
        self.frame = self._Frame()
        self.overlay = self._Overlay()
        self.pipeline = self._Pipeline()
        self.win._region_frame = self.frame
        self.win.overlay = self.overlay
        self.win.pipeline = self.pipeline
        self.win._live_region = (200, 120, 300, 200)

    def tearDown(self):
        win32.monitor_rect_at = self._orig_monitor

    def test_valid_commit_saves_and_updates_target(self):
        # 离屏平台 dpr=1，逻辑坐标即物理坐标
        with mock.patch("app.main.save_config") as save:
            self.win._on_frame_committed(QRect(210, 130, 400, 300))
            save.assert_called_once()
        self.assertEqual(self.win._live_region, (210, 130, 400, 300))
        self.assertEqual(self.win.cfg["live_region"], [210, 130, 400, 300])

    def test_commit_while_running_hot_swaps_region(self):
        self.win._started = True
        self.win._run_region = (200, 120, 300, 200)
        with mock.patch("app.main.save_config"):
            self.win._on_frame_committed(QRect(240, 160, 500, 320))
        self.assertEqual(self.pipeline.regions, [(240, 160, 500, 320)])
        self.assertEqual(self.overlay.geo, [QRect(240, 160, 500, 320)])
        self.assertEqual(self.win._run_region, (240, 160, 500, 320))

    def test_commit_not_running_does_not_touch_pipeline(self):
        self.win._started = False
        with mock.patch("app.main.save_config"):
            self.win._on_frame_committed(QRect(240, 160, 500, 320))
        self.assertEqual(self.pipeline.regions, [])

    def test_cross_screen_commit_bounces_back(self):
        with mock.patch("app.main.save_config") as save:
            self.win._on_frame_committed(QRect(1800, 1000, 400, 300))
            save.assert_not_called()
        self.assertEqual(self.win._live_region, (200, 120, 300, 200))
        self.assertEqual(self.frame.boxes[-1], QRect(200, 120, 300, 200),
                         "越界的框要弹回原位置")

    def test_unchanged_commit_is_noop(self):
        with mock.patch("app.main.save_config") as save:
            self.win._on_frame_committed(QRect(200, 120, 300, 200))
            save.assert_not_called()


class TestPipelineRegionHotUpdate(unittest.TestCase):
    """运行中拖框：set_region 要让捕获线程换矩形，不重启线程。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_set_region_takes_effect_without_restart(self):
        import time

        import numpy as np

        from app import pipeline as pipe_mod

        grabs, made = [], []

        class FakeCap:
            def __init__(self, w, h, hwnd=None):
                made.append((w, h, hwnd))
                self.width, self.height = w, h

            def grab(self, x, y):
                grabs.append((x, y, self.width, self.height))
                return np.zeros((self.height, self.width, 4), np.uint8)

            def close(self):
                pass

        class FakeOcr:
            def run(self, _crop, offset=(0, 0)):
                return []

        class DummyService:
            last_ms = 0.0
            last_engine = "stub"

            class cache:
                hit_rate = 0.0

            def translate(self, texts, _lang, on_line=None):
                return [""] * len(texts)

        orig_cap, orig_ocr = pipe_mod.ScreenCapturer, pipe_mod.OcrEngine
        pipe_mod.ScreenCapturer, pipe_mod.OcrEngine = FakeCap, FakeOcr
        try:
            p = pipe_mod.Pipeline(None, service=DummyService())
            p.start(None, 1.0, region=(300, 200, 640, 200))
            for _ in range(100):
                self.app.processEvents()
                if grabs:
                    break
                time.sleep(0.02)
            self.assertEqual(grabs[0][:2], (300, 200))
            p.set_region((500, 400, 800, 240))
            for _ in range(150):
                self.app.processEvents()
                if grabs and grabs[-1][:2] == (500, 400):
                    break
                time.sleep(0.02)
            self.assertEqual(p._region, (500, 400, 800, 240))
            self.assertEqual(grabs[-1][:2], (500, 400))
            self.assertEqual((grabs[-1][2], grabs[-1][3]), (800, 240),
                             "换矩形后要重建抓屏器")
            p.stop()
        finally:
            pipe_mod.ScreenCapturer, pipe_mod.OcrEngine = orig_cap, orig_ocr


class TestPipelineRegion(unittest.TestCase):
    """region 参数要真的落到捕获线程：构造的抓屏器不带 hwnd、grab 用区域坐标。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_capture_loop_uses_region(self):
        import time

        import numpy as np

        from app import pipeline as pipe_mod

        grabs = []
        made = []

        class FakeCap:
            def __init__(self, w, h, hwnd=None):
                made.append((w, h, hwnd))
                self.width, self.height = w, h
                self._closed = False

            def grab(self, x, y):
                grabs.append((x, y, self.width, self.height))
                # 纯色帧：差分首帧会返回整块 ROI
                return np.zeros((self.height, self.width, 4), np.uint8)

            def close(self):
                self._closed = True

        class FakeOcr:
            def __init__(self):
                pass

            def run(self, _crop, offset=(0, 0)):
                return []

        class DummyService:
            last_ms = 0.0
            last_engine = "stub"

            class cache:
                hit_rate = 0.0

            def translate(self, texts, _lang, on_line=None):
                return [""] * len(texts)

        orig_cap = pipe_mod.ScreenCapturer
        orig_ocr = pipe_mod.OcrEngine
        pipe_mod.ScreenCapturer = FakeCap
        pipe_mod.OcrEngine = FakeOcr
        try:
            p = pipe_mod.Pipeline(None, service=DummyService())
            p.start(None, 1.0, region=(300, 200, 640, 200))
            for _ in range(100):
                self.app.processEvents()
                if grabs:
                    break
                time.sleep(0.02)
            p.stop()
        finally:
            pipe_mod.ScreenCapturer = orig_cap
            pipe_mod.OcrEngine = orig_ocr

        self.assertTrue(made, "没有创建抓屏器")
        self.assertEqual(made[0][:2], (640, 200))
        self.assertIsNone(made[0][2], "区域模式不应把 hwnd 传给抓屏器")
        self.assertTrue(grabs, "捕获线程没有抓帧")
        self.assertEqual(grabs[0][:2], (300, 200))


if __name__ == "__main__":
    unittest.main()