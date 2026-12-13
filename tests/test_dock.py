"""功能条贴边状态机：浮动/贴边/收缩、hover 延迟、pin、suspend/resume、吸附预览。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QEvent, QRect  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from app.dock import (  # noqa: E402
    BAR_THICK, HOVER_DELAY, EdgeDock, snap_preview_rect,
)
from app.mini_state import COLLAPSED, DOCKED, FLOAT  # noqa: E402


class TestDockStateMachine(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.screen = QRect(0, 0, 800, 600)
        self.panel = QWidget(None)
        self.panel.setFixedSize(200, 40)
        self.panel.move(300, 200)
        self.panel.show()
        self.dock = EdgeDock(self.panel, screen_provider=lambda: self.screen)
        self.app.processEvents()

    def tearDown(self):
        self.dock.shutdown()
        self.panel.close()
        self.app.processEvents()

    def _hover_bar(self):
        QApplication.sendEvent(self.dock.bar, QEvent(QEvent.Enter))

    def _leave_panel(self):
        QApplication.sendEvent(self.panel, QEvent(QEvent.Leave))

    def test_dock_right_collapses_to_edge_bar(self):
        self.dock.dock("right")
        self.assertEqual(self.dock.state(), COLLAPSED)
        self.assertEqual(self.dock.edge, "right")
        self.assertFalse(self.panel.isVisible())
        self.assertTrue(self.dock.bar.isVisible())
        g = self.dock.bar.geometry()
        self.assertEqual(g.width(), BAR_THICK)
        self.assertEqual(g.height(), 40)
        self.assertEqual(g.right(), self.screen.right())
        self.assertEqual(g.top(), 200)

    def test_hover_has_delay_then_expands(self):
        self.dock.dock("right")
        self._hover_bar()
        QTest.qWait(HOVER_DELAY // 2)
        self.assertFalse(self.dock.expanded)
        QTest.qWait(HOVER_DELAY - HOVER_DELAY // 2 + 80)
        self.assertTrue(self.dock.expanded)
        QTest.qWait(180)
        self.assertTrue(self.panel.isVisible())
        self.assertFalse(self.dock.bar.isVisible())
        self.assertEqual(self.dock.state(), DOCKED)

    def test_leave_collapses_after_delay(self):
        self.dock.dock("right")
        self.dock.expand()
        QTest.qWait(180)
        self._leave_panel()
        QTest.qWait(200)
        self.assertTrue(self.dock.expanded)
        QTest.qWait(220)
        self.assertEqual(self.dock.state(), COLLAPSED)
        self.assertFalse(self.panel.isVisible())
        self.assertTrue(self.dock.bar.isVisible())

    def test_pin_blocks_auto_collapse(self):
        self.dock.dock("right")
        self.dock.expand()
        self.dock.set_pinned(True)
        self._leave_panel()
        QTest.qWait(450)
        self.assertTrue(self.dock.expanded)
        self.assertTrue(self.dock.pinned)
        self.dock.set_pinned(False)
        self._leave_panel()
        QTest.qWait(450)
        self.assertEqual(self.dock.state(), COLLAPSED)
        self.assertFalse(self.dock.pinned)

    def test_suspend_resume_keeps_three_forms(self):
        # 浮动
        self.dock.suspend()
        self.assertFalse(self.panel.isVisible())
        self.assertFalse(self.dock.bar.isVisible())
        self.dock.resume()
        self.assertTrue(self.panel.isVisible())
        self.assertFalse(self.dock.bar.isVisible())
        self.assertEqual(self.dock.state(), FLOAT)

        # 收缩
        self.dock.dock("right")
        self.dock.suspend()
        self.assertFalse(self.dock.bar.isVisible())
        self.dock.resume()
        self.assertEqual(self.dock.state(), COLLAPSED)
        self.assertTrue(self.dock.bar.isVisible())
        self.assertFalse(self.panel.isVisible())

        # 贴边展开
        self.dock.expand()
        QTest.qWait(180)
        self.dock.suspend()
        self.assertFalse(self.panel.isVisible())
        self.dock.resume()
        self.assertEqual(self.dock.state(), DOCKED)
        self.assertTrue(self.panel.isVisible())
        self.assertFalse(self.dock.bar.isVisible())
        self.assertEqual(self.dock.edge, "right")

    def test_set_state_restores_docked_and_collapsed(self):
        self.dock.set_state("left", collapsed=False)
        self.dock.resume()
        self.assertEqual(self.dock.state(), DOCKED)
        self.assertEqual(self.dock.edge, "left")
        self.assertTrue(self.panel.isVisible())

        self.dock.set_state("bottom", collapsed=True)
        self.dock.resume()
        self.assertEqual(self.dock.state(), COLLAPSED)
        self.assertEqual(self.dock.edge, "bottom")
        self.assertFalse(self.panel.isVisible())
        self.assertTrue(self.dock.bar.isVisible())

    def test_snap_preview_rect_all_edges(self):
        panel = QRect(300, 200, 200, 40)
        self.assertEqual(snap_preview_rect("left", panel, self.screen),
                         QRect(0, 200, 3, 40))
        self.assertEqual(snap_preview_rect("right", panel, self.screen),
                         QRect(797, 200, 3, 40))
        self.assertEqual(snap_preview_rect("top", panel, self.screen),
                         QRect(300, 0, 200, 3))
        self.assertEqual(snap_preview_rect("bottom", panel, self.screen),
                         QRect(300, 597, 200, 3))

    def test_preview_shows_near_edge_and_hides_away(self):
        self.panel.move(590, 200)          # 右缘 789，距边 10px
        QTest.qWait(30)
        self.assertTrue(self.dock.preview.isVisible())
        g = self.dock.preview.geometry()
        self.assertEqual(g.right(), self.screen.right())
        self.assertEqual(g.top(), 200)

        self.panel.move(300, 200)
        QTest.qWait(30)
        self.assertFalse(self.dock.preview.isVisible())

    def test_drag_settle_docks_and_emits_changed(self):
        changes = []
        self.dock.changed.connect(lambda: changes.append(1))
        self.panel.move(590, 200)
        QTest.qWait(240)                   # MOVE_SETTLE 160ms
        self.assertEqual(self.dock.state(), COLLAPSED)
        self.assertTrue(changes)


if __name__ == "__main__":
    unittest.main()
