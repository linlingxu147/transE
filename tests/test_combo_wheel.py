"""下拉框滚轮防护回归测试。

背景：Qt 6（Fusion）的 QComboBox 只要光标停在框上就响应滚轮，不看焦点。
实时翻译页的「引擎」框被误滚一格就会触发 currentIndexChanged → 重载模型，
滚动页面时明显卡顿。ui_kit.ComboBox 忽略收起状态下的滚轮事件。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _wheel(widget, dy: int = -120):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    c = widget.rect().center()
    return QWheelEvent(
        QPointF(c), QPointF(widget.mapToGlobal(c)),
        QPoint(), QPoint(0, dy),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate, False,
    )


class TestComboWheelGuard(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_combo_ignores_wheel_and_does_not_change_index(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        from app.ui_kit import ComboBox

        cb = ComboBox()
        cb.addItems(["引擎 A", "引擎 B", "引擎 C"])
        cb.setCurrentIndex(0)
        fired: list[int] = []
        cb.currentIndexChanged.connect(fired.append)
        ev = _wheel(cb)
        QApplication.sendEvent(cb, ev)
        self.assertEqual(cb.currentIndex(), 0)
        self.assertEqual(fired, [])
        # ignore 状态是滚轮继续冒泡到外层 QScrollArea 的前提
        self.assertFalse(ev.isAccepted())
        # 滚轮不该能把焦点吸到框上
        self.assertEqual(cb.focusPolicy(), Qt.StrongFocus)

    def test_wheel_still_reaches_popup_when_open(self):
        from PySide6.QtWidgets import QApplication
        from app.ui_kit import ComboBox

        cb = ComboBox()
        cb.addItems(["一", "二"])
        cb.showPopup()
        self.app.processEvents()
        ev = _wheel(cb)
        QApplication.sendEvent(cb, ev)
        self.assertTrue(ev.isAccepted())


if __name__ == "__main__":
    unittest.main()