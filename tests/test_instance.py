"""单实例：第二次启动不另开进程，通过本地套接字让已有实例露脸。"""
from __future__ import annotations

import os
import sys
import unittest
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.instance import SingleInstance  # noqa: E402


class TestSingleInstance(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_second_launch_requests_show(self):
        name = f"transE-test-{uuid.uuid4().hex}"
        first = SingleInstance(name)
        self.assertTrue(first.try_start())
        hits = []
        first.show_requested.connect(lambda: hits.append(1))

        second = SingleInstance(name)
        self.assertFalse(second.try_start())
        QTest.qWait(300)
        self.assertEqual(len(hits), 1)

        second.close()
        first.close()

        third = SingleInstance(name)
        self.assertTrue(third.try_start())
        third.close()


if __name__ == "__main__":
    unittest.main()
