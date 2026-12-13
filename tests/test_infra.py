"""基础设施回归：日志骨架、异常分级上报、生词本容错、下载哈希。

这些是"出问题时还能不能看见问题"的地基，坏了不会让译文错，但会让所有
现场消失（日志不落地、异常显示成正常、损坏文件静默丢光）。
"""
from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from unittest import mock

from PySide6.QtCore import Qt

ROOT = Path(__file__).resolve().parents[1]
import sys  # noqa: E402

sys.path.insert(0, str(ROOT))

import app.pipeline as pl  # noqa: E402
from app import log as logmod  # noqa: E402
from app.learning import VocabBook  # noqa: E402
from app.translate import TranslationCache  # noqa: E402


class TestLogging(unittest.TestCase):
    def test_writes_file_and_second_setup_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            with _env_ctx({"TRANSE_LOG_DIR": td}):
                logmod.reset_for_tests()
                self.addCleanup(logmod.reset_for_tests)

                logmod.setup_logging()
                logmod.setup_logging()          # 幂等：不能叠两个 handler

                root = logging.getLogger(logmod.ROOT_NAME)
                self.assertEqual(len(root.handlers), 1,
                                 "重复 setup 叠了多个 handler，日志会双写")

                logmod.get_logger("t").warning("hello %s", "world")
                for h in root.handlers:
                    h.flush()
                text = (Path(td) / "transE.log").read_text("utf-8")
                self.assertIn("hello world", text)
                self.assertIn("transE.t", text)
                # Windows 上 handler 不关就删不掉临时目录（WinError 32）
                logmod.reset_for_tests()


class _env_ctx:
    """临时改环境变量，退出时还原（缺省的也还原成"不存在"）。"""

    def __init__(self, values: dict):
        self._values = values
        self._saved: dict = {}

    def __enter__(self):
        for k, v in self._values.items():
            self._saved[k] = os.environ.get(k)
            os.environ[k] = v
        return self

    def __exit__(self, *exc):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._saved.clear()
        return False


class TestPipelineWarnChannel(unittest.TestCase):
    """捕获/OCR/翻译报错必须走 warn：以前三处都走 status，而 status 在主窗口
    接的是 kind="ok"，引擎已经哑了却显示一切正常。"""

    # 本用例故意让捕获环抛异常，pipeline 会打 traceback（测试没配 handler
    # 时走 lastResort 打到 stderr），把套件输出冲乱。断言只看信号，不看日志。
    def setUp(self):
        logging.disable(logging.ERROR)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_capture_exception_emits_warn_not_status(self):
        warns: list[str] = []
        statuses: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            pipe = None
            try:
                with mock.patch.object(pl, "OcrEngine", return_value=object()), \
                        mock.patch.object(pl, "ScreenCapturer", _DummyCap), \
                        mock.patch.object(pl, "get_window_rect",
                                          side_effect=RuntimeError("boom")):
                    pipe = pl.Pipeline(cache)
                    # 没有事件循环时跨线程信号会被排队丢弃，强制直连
                    pipe.warn.connect(warns.append, Qt.DirectConnection)
                    pipe.status.connect(statuses.append, Qt.DirectConnection)
                    pipe.start(4242, 1.0)
                    deadline = time.time() + 8
                    while time.time() < deadline and not warns:
                        time.sleep(0.05)
                    pipe.stop()
            finally:
                if pipe is not None:
                    pipe.stop()
                cache.close()

        self.assertTrue(warns, "捕获异常没有走 warn 通道")
        self.assertIn("捕获异常", warns[0])
        self.assertFalse([s for s in statuses if "异常" in s],
                         "异常仍然走了 status（会被显示成正常样式）")


class _DummyCap:
    def __init__(self, *a, **kw):
        pass

    def grab(self, *a):
        raise RuntimeError("不该被调用")

    def close(self):
        pass


class TestVocabBookRobustness(unittest.TestCase):
    # 这里刻意喂坏文件，logger 会把 traceback 打到 stderr（测试没配 handler
    # 时走 lastResort），把套件输出冲得很乱——本类断言的是行为，不是日志。
    def setUp(self):
        logging.disable(logging.ERROR)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_non_list_json_is_handled_and_not_lost(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "vocab.json"
            path.write_text('{"word": "hello"}', encoding="utf-8")
            book = VocabBook(path)
            self.assertEqual(len(book), 0)
            # 结构异常不该让后续 add 崩在 str 上
            self.assertTrue(book.add("world", "世界"))
            self.assertEqual(len(book), 1)

    def test_corrupt_file_is_archived(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "vocab.json"
            path.write_text("{not json", encoding="utf-8")
            book = VocabBook(path)
            self.assertEqual(len(book), 0)
            self.assertTrue(path.with_name("vocab.json.corrupt").exists(),
                            "坏文件没留档，下一次保存就永久覆盖了")

    def test_entries_without_word_are_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "vocab.json"
            path.write_text('[{"meaning": "x"}, {"word": "ok", "meaning": "好"}, 3]',
                            encoding="utf-8")
            book = VocabBook(path)
            self.assertEqual([it["word"] for it in book.all()], ["ok"])


class TestThreadCrashIsLogged(unittest.TestCase):
    def test_thread_excepthook_writes_the_traceback(self):
        """工作线程崩溃必须留证据：GUI 里看到的就是"功能突然没反应"。"""

        def boom():
            raise ValueError("thread exploded")

        with tempfile.TemporaryDirectory() as td:
            with _env_ctx({"TRANSE_LOG_DIR": td}):
                logmod.reset_for_tests()
                self.addCleanup(logmod.reset_for_tests)
                logmod.setup_logging()
                t = threading.Thread(target=boom, name="boom-worker")
                t.start()
                t.join(5)
                root = logging.getLogger(logmod.ROOT_NAME)
                for h in root.handlers:
                    h.flush()
                text = (Path(td) / "transE.log").read_text("utf-8")
                self.assertIn("boom-worker", text)
                self.assertIn("thread exploded", text)
                logmod.reset_for_tests()


class TestWarnPresentation(unittest.TestCase):
    """告警要"看得见、不频闪、能自愈"：三件事缺一件就变成新的坑。"""

    def _panel(self):
        from app.main import ControlPanel

        p = ControlPanel.__new__(ControlPanel)     # 不建控件，只测这三个方法
        p._last_warn = ""
        p._last_warn_ts = 0.0
        p._mini_error = None
        p._mini_error_source = ""
        p.calls = []
        p._show_hint = lambda *a, **k: p.calls.append((a, k))
        return p

    def test_warn_uses_warn_style(self):
        p = self._panel()
        p.on_warn("捕获异常：boom")
        self.assertEqual(len(p.calls), 1)
        self.assertEqual(p.calls[0][0][1], "warn")   # kind 是位置参数

    def test_repeated_identical_warn_is_debounced(self):
        """捕获环每 300ms 复投同一个异常，提示不能跟着频闪。"""
        p = self._panel()
        for _ in range(10):
            p.on_warn("捕获异常：boom")
        self.assertEqual(len(p.calls), 1)

    def test_different_message_or_after_window_shows_again(self):
        p = self._panel()
        p.on_warn("捕获异常：a")
        p.on_warn("OCR 异常：b")
        self.assertEqual(len(p.calls), 2)
        p._last_warn_ts -= 10          # 过了去抖窗，同一句也要再提示
        p.on_warn("OCR 异常：b")
        self.assertEqual(len(p.calls), 3)

    def test_normal_status_clears_the_pipeline_error(self):
        """一次瞬时异常不该让功能条挂红灯到重启。"""
        p = self._panel()
        p._mini_error = {"text": "捕获异常", "detail": "捕获异常"}
        p._mini_error_source = "pipeline"
        p.on_status("已启动")
        self.assertIsNone(p._mini_error, "正常进度回来后错误没撤")
        self.assertEqual(p.calls[-1][0][1], "ok")

    def test_normal_status_keeps_other_sources_error(self):
        p = self._panel()
        p._mini_error = {"text": "引擎加载失败", "detail": "x"}
        p._mini_error_source = "engine"
        p.on_status("已启动")
        self.assertIsNotNone(p._mini_error, "不该顺手清掉别的子系统的错误")


if __name__ == "__main__":
    unittest.main()
