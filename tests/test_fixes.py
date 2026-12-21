"""本轮审查修复的回归测试。

覆盖：游戏页日志跨线程投递、Pipeline OCR 换代作废、TranslateService 入口快照
与本轮统计、VLM/Qwen 启动失败清理、语音发音冷却重试、剪贴板粘贴后还原、
LlamaServer 重试不重复回调、store 快照拷贝与 style_rev、文件原子写盘、
settings.json 类型校验。全部不依赖真实窗口、模型或网络。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class _StubService:
    """最小翻译服务：只回显原文，供 Pipeline 构造用。"""

    def translate(self, texts, target="zh", on_line=None, **kw):
        return list(texts)


class TestGamePageLogging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_worker_log_goes_through_qt_signal(self):
        from app.ui_game import GamePage

        page = GamePage()
        page.proj = SimpleNamespace(sink=None)
        page._run("测试", lambda: {"units": 0})
        worker = page.worker
        self.assertIsNotNone(worker)
        # sink 必须是信号 emit（跨线程队列投递），不能是页面 _log 绑定方法
        self.assertIs(page.proj.sink.__self__, worker.log)
        self.assertEqual(page.proj.sink.__name__, "emit")
        self.assertTrue(worker.wait(2000))
        self.app.processEvents()
        self.assertIn("共抽出 0 条", page.log_view.toPlainText())


class TestPipelineOcrInvalidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_inflight_ocr_result_dropped_when_epoch_changes(self):
        from app.pipeline import Pipeline, _FrameJob
        from app.translate import TranslationCache
        from app.vision import TextBlock

        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            try:
                p = Pipeline(cache, service=_StubService())
                p._running.set()
                p._session = 1
                p._epoch = 1
                blocks = [TextBlock(rect=(0, 0, 20, 12), text="Old window")]

                class FakeEngine:
                    def run(self, crop, offset=(0, 0)):
                        # engine.run 期间窗口缩放/重启换代：本轮结果必须作废
                        p._epoch += 1
                        p._running.clear()
                        return list(blocks)

                p._ocr_q.put_nowait(_FrameJob([(0, 0, 20, 12)],
                                              np.zeros((40, 60, 4), np.uint8), 1))
                with mock.patch("app.pipeline.OcrEngine", FakeEngine):
                    t = threading.Thread(target=p._ocr_loop, daemon=True)
                    t.start()
                    t.join(timeout=2)
                self.assertFalse(t.is_alive())
                self.assertEqual(len(p.store), 0)
            finally:
                cache.close()


class TestTranslateSnapshotAndStats(unittest.TestCase):
    def test_primary_snapshot_wins_over_midcall_switch(self):
        from app.translate import (TranslateService, TranslationCache,
                                   translate_with_stats)

        class FakeEng:
            def __init__(self, name, out):
                self.name = name
                self.spec = SimpleNamespace(src="en")
                self.out = out

            def translate(self, texts, target="zh", source="en", on_line=None):
                return [self.out] * len(texts)

        class SwitchEng(FakeEng):
            def __init__(self):
                super().__init__("local:A", "甲")
                self.svc = None

            def translate(self, texts, target="zh", source="en", on_line=None):
                # 模拟工作线程正在翻译时，GUI 线程把引擎切成 B
                self.svc.primary = FakeEng("local:B", "乙")
                return ["甲"] * len(texts)

        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            try:
                a = SwitchEng()
                svc = TranslateService(cache, primary=a, use_glossary=False,
                                       auto_lang=False)
                a.svc = svc
                out, info = translate_with_stats(svc, ["hello"], "zh")
                self.assertEqual(out, ["甲"])
                self.assertEqual(info["engine"], "local:A")
                self.assertFalse(info["degraded"])
                self.assertEqual(info["error"], "")
                self.assertEqual(cache.get("hello", "zh", "local:A"), "甲")
                self.assertIsNone(cache.get("hello", "zh", "local:B"))
            finally:
                cache.close()

    def test_stats_dict_isolated_between_calls(self):
        from app.translate import (TranslateService, TranslationCache,
                                   translate_with_stats)

        class Flaky:
            name = "local:flaky"
            spec = SimpleNamespace(src="en")

            def translate(self, texts, target="zh", source="en", on_line=None):
                if texts[0] == "boom":
                    raise RuntimeError("CUDA error")
                return ["好的"] * len(texts)

        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            try:
                svc = TranslateService(cache, primary=Flaky(), use_glossary=False,
                                       auto_lang=False)
                out, bad = translate_with_stats(svc, ["boom"], "zh")
                # 兜底回原文并标记降级
                self.assertEqual(out, ["boom"])
                self.assertTrue(bad["degraded"])
                self.assertIn("CUDA error", bad["error"])
                out2, good = translate_with_stats(svc, ["fine"], "zh")
                self.assertEqual(out2, ["好的"])
                self.assertFalse(good["degraded"])
                self.assertEqual(good["error"], "")
            finally:
                cache.close()


class TestMultiWarmDedupe(unittest.TestCase):
    """NLLB 当主引擎时不能再预热第二份同款多语引擎（两份合计 7.5 GB）。"""

    def _make(self, primary_spec, multi_spec=None, multi_obj=None):
        from app.translate import TranslateService, TranslationCache

        class FakeEng:
            name = "local:fake"

            def __init__(self, spec):
                self.spec = spec

            def translate(self, texts, target="zh", source="en", on_line=None):
                return list(texts)

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cache = TranslationCache(Path(td.name) / "cache.db")
        self.addCleanup(cache.close)
        svc = TranslateService(cache, primary=FakeEng(primary_spec),
                               use_glossary=False, auto_lang=False)
        svc._multi_spec = lambda: multi_spec
        loaded = []
        svc._get_multi = lambda: loaded.append(1) or multi_obj
        return svc, loaded, FakeEng

    def test_skips_when_primary_is_same_nllb(self):
        spec = SimpleNamespace(id="nllb-200-600m-int8", src="*")
        svc, loaded, _ = self._make(spec, spec)
        svc.warm_multi()
        self.assertEqual(loaded, [])

    def test_skips_when_primary_handles_all_languages(self):
        multi = SimpleNamespace(id="nllb-200-600m-int8", src="*")
        svc, loaded, _ = self._make(
            SimpleNamespace(id="hymt3-1.8b-q4", src="*"), multi)
        svc.warm_multi()
        self.assertEqual(loaded, [])

    def test_loads_when_primary_is_bilingual(self):
        multi = SimpleNamespace(id="nllb-200-600m-int8", src="*")
        svc, loaded, _ = self._make(
            SimpleNamespace(id="opus-mt-en-zh-int8", src="en"), multi,
            multi_obj=object())
        svc.warm_multi()
        self.assertEqual(loaded, [1])

    def test_switch_to_multilingual_releases_multi(self):
        multi_spec = SimpleNamespace(id="nllb-200-600m-int8", src="*")
        closed = []

        class Multi:
            spec = multi_spec

            def close(self):
                closed.append(1)

        svc, _, FakeEng = self._make(
            SimpleNamespace(id="opus-mt-en-zh-int8", src="en"), multi_spec,
            multi_obj=Multi())
        svc.multi = Multi()
        svc.primary = FakeEng(multi_spec)
        self.assertIsNone(svc.multi)
        self.assertEqual(closed, [1])


class TestServerBootCleanup(unittest.TestCase):
    def test_vlm_boot_failure_terminates_and_closes_log(self):
        from app.vl_ocr import VlOcrEngine

        killed = []

        class Proc:
            def poll(self):
                return None

            def terminate(self):
                killed.append("terminate")

            def wait(self, timeout=None):
                return 0

            def kill(self):
                killed.append("kill")

        eng = VlOcrEngine(boot_timeout=0.05)
        with tempfile.TemporaryDirectory() as td:
            log = open(Path(td) / "vl.log", "w", encoding="utf-8")

            def fake_boot():
                # 进程已经起着、健康检查超时：ensure 必须负责掐掉并关日志
                eng._proc = Proc()
                eng._log = log
                raise RuntimeError("超时")

            with mock.patch.object(eng, "_boot", side_effect=fake_boot):
                with self.assertRaises(RuntimeError):
                    eng.ensure()
            self.assertEqual(killed, ["terminate"])
            self.assertIsNone(eng._proc)
            self.assertIsNone(eng._log)
            self.assertTrue(log.closed)
            eng.close()
            with self.assertRaises(RuntimeError):
                eng.ensure()

    def test_qwen_boot_failure_terminates_and_closes_log(self):
        from app.supervisor import QwenChat

        killed = []

        class Proc:
            def poll(self):
                return None

            def terminate(self):
                killed.append("terminate")

            def wait(self, timeout=None):
                return 0

            def kill(self):
                killed.append("kill")

        q = QwenChat(boot_timeout=0.05)
        with tempfile.TemporaryDirectory() as td:
            log = open(Path(td) / "qwen.log", "w", encoding="utf-8")

            def fake_boot():
                q._proc = Proc()
                q._log = log
                raise RuntimeError("超时")

            with mock.patch.object(q, "_boot", side_effect=fake_boot):
                with self.assertRaises(RuntimeError):
                    q.ensure()
            self.assertEqual(killed, ["terminate"])
            self.assertIsNone(q._proc)
            self.assertTrue(log.closed)
            q.close()
            with self.assertRaises(RuntimeError):
                q.ensure()


class TestSpeechRecovery(unittest.TestCase):
    def test_say_retries_after_cooldown(self):
        from app.speech import RETRY_BACKOFF, Speaker

        sp = Speaker()
        sp._failed = True
        sp._fail_ts = time.monotonic() - RETRY_BACKOFF - 1
        ensured = []
        sp._ensure = lambda: ensured.append(1)
        sp.say("你好")
        self.assertEqual(ensured, [1])
        self.assertFalse(sp._failed)
        self.assertEqual(sp._q.get_nowait(), "你好")
        sp._q.task_done()


class TestClipboardRestore(unittest.TestCase):
    def test_paste_restores_previous_text(self):
        from app import typer

        seq = []
        with mock.patch.object(typer, "_read_clipboard_text", return_value="OLD"), \
                mock.patch.object(typer, "_set_clipboard",
                                  side_effect=lambda t: seq.append(t) or True), \
                mock.patch.object(typer, "_send", return_value=True), \
                mock.patch.object(typer.time, "sleep", lambda s: None):
            self.assertTrue(typer.paste_text("NEW", enter=False))
        self.assertEqual(seq, ["NEW", "OLD"])


class TestLlamaRetryDedupe(unittest.TestCase):
    def test_retry_does_not_double_fire(self):
        from app.models.llama_server import LlamaServerTranslator

        eng = object.__new__(LlamaServerTranslator)
        eng._lock = threading.RLock()
        eng._closed = False
        eng._fails = 0
        eng.last_ms = 0.0
        eng._alive = lambda: True
        eng._reboot = lambda: True
        attempts = []

        def fake_run(texts, target, fire=None):
            attempts.append(1)
            fire(0, "甲")
            if len(attempts) == 1:
                raise RuntimeError("server hiccup")
            return ["甲", "乙"]

        eng._run_batch = fake_run
        got = []
        out = eng.translate(["a", "b"], "zh",
                            on_line=lambda i, v: got.append((i, v)))
        self.assertEqual(out, ["甲", "乙"])
        self.assertEqual(got, [(0, "甲")])


class TestStoreSnapshotAndStyleRev(unittest.TestCase):
    def test_snapshot_is_copy_and_style_rev_bumps(self):
        from app.store import RegionStore
        from app.vision import TextBlock

        st = RegionStore()
        frame = np.full((80, 300, 4), 200, np.uint8)
        blk = TextBlock(rect=(20, 20, 100, 24), text="Settings")
        st.replace_rect((0, 0, 300, 80), [blk], frame, full_frame=True)
        first = st.snapshot()[0]
        first.meta["stale"] = True
        first.tgt = "被改"
        again = st.snapshot()[0]
        self.assertNotIn("stale", again.meta)
        self.assertEqual(again.tgt, "")
        rev0 = again.style_rev
        st.replace_rect((0, 0, 300, 80), [blk], frame, full_frame=True)
        self.assertGreater(st.snapshot()[0].style_rev, rev0)


class TestAtomicOutput(unittest.TestCase):
    def test_failed_write_leaves_no_target_or_part(self):
        from app import filetranslate as ft

        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "out.txt"
            with self.assertRaises(RuntimeError):
                with ft._atomic_output(dst) as tmp:
                    tmp.write_text("half", "utf-8")
                    raise RuntimeError("boom")
            self.assertFalse(dst.exists())
            self.assertFalse((Path(td) / "out.part.txt").exists())


class TestConfigSanitize(unittest.TestCase):
    def test_wrong_types_fall_back_to_defaults(self):
        from app.main import _sanitize_config

        defaults = {
            "llm_enabled": False, "bridge_port": 18765, "target_lang": "zh",
            "peek_trigger": {"kind": "key", "vk": 163}, "mini_x": None,
        }
        out = _sanitize_config({
            "llm_enabled": "false", "bridge_port": "abc", "target_lang": 5,
            "peek_trigger": [], "mini_x": 12, "extra_key": 1,
        }, defaults)
        self.assertIs(out["llm_enabled"], False)
        self.assertEqual(out["bridge_port"], 18765)
        self.assertEqual(out["target_lang"], "zh")
        self.assertEqual(out["peek_trigger"], {"kind": "key", "vk": 163})
        self.assertEqual(out["mini_x"], 12)
        self.assertEqual(out["extra_key"], 1)


class TestTitlePatchAndTextColor(unittest.TestCase):
    """粗体大标题的 L1.5 贴片与字色采样回归。

    旧实现用外扩框内全部像素的中位色当背景基准：粗体大标题字形占掉框内
    一半以上像素时中位色被拉成灰，边界检查误判压字 → edge_patch 返回
    None → 退回半透明底衬，原文透出残影；text_color 也会把底色当成字色。
    """

    @staticmethod
    def _bold_title_frame():
        from app.vision import text_color  # noqa: F401  (确保模块可导入)
        frame = np.full((100, 300, 4), 0, np.uint8)
        frame[:, :, :3] = (44, 44, 48)
        frame[:, :, 3] = 255
        x, y, w, h = 20, 20, 160, 30
        for col in range(x, x + w):
            if (col // 10) % 5 < 3:          # 60% 笔画覆盖率的粗竖条
                frame[y:y + h, col, :3] = (235, 235, 235)
        return frame, (x, y, w, h)

    def test_edge_patch_covers_bold_title(self):
        from app.vision import edge_patch

        frame, rect = self._bold_title_frame()
        patch = edge_patch(frame, rect)
        self.assertIsNotNone(patch, "粗体标题不应被误判为边界压字")
        self.assertEqual(patch.shape, (rect[3], rect[2], 3))
        # 贴片必须是纯底色，不能把字形的亮像素带进去
        self.assertLessEqual(int(np.abs(patch.astype(int) - np.array([44, 44, 48])).max()), 2)

    def test_text_color_of_bold_title_is_bright(self):
        from app.vision import text_color

        frame, rect = self._bold_title_frame()
        fg = text_color(frame, rect)
        self.assertTrue(all(c > 200 for c in fg), f"字色被采成了底色: {fg}")

    def test_text_color_on_orange_button(self):
        from app.vision import text_color

        frame = np.full((100, 300, 4), 0, np.uint8)
        frame[:, :, :3] = (40, 120, 230)          # BGR 橙
        frame[:, :, 3] = 255
        x, y, w, h = 40, 30, 200, 40
        for col in range(x, x + w):
            if ((col - x) // 8) % 4 == 0:          # 25% 笔画
                frame[y:y + h, col, :3] = (255, 255, 255)
        fg = text_color(frame, (x, y, w, h))
        self.assertTrue(all(c > 200 for c in fg), f"橙底白字采色错误: {fg}")

    def test_text_color_on_tight_highlight_row(self):
        from app.vision import text_color

        frame = np.full((100, 320, 4), 0, np.uint8)
        frame[:, :, :3] = (28, 28, 28)             # 页面底
        frame[:, :, 3] = 255
        frame[31:59, 12:300, :3] = (60, 60, 62)    # 只比文字高 4px 的高亮行
        x, y, w, h = 30, 33, 240, 24
        for col in range(x, x + w):
            if ((col - x) // 10) % 3 == 0:         # 30% 笔画
                frame[y:y + h, col, :3] = (230, 230, 230)
        fg = text_color(frame, (x, y, w, h))
        self.assertTrue(all(c > 190 for c in fg), f"高亮行里的字色采样错误: {fg}")

    def test_edge_patch_rejects_contaminated_boundary(self):
        from app.vision import edge_patch

        frame = np.full((100, 300, 4), 0, np.uint8)
        frame[:, :, :3] = (44, 44, 48)
        frame[:, :, 3] = 255
        x, y, w, h = 40, 30, 100, 24
        # 左右边界列（外扩 4px 处）正好压着相邻文字，且两列颜色相近
        frame[y:y + h, x - 4, :3] = (235, 235, 230)
        frame[y:y + h, x + w + 4, :3] = (235, 235, 230)
        self.assertIsNone(edge_patch(frame, (x, y, w, h)))


if __name__ == "__main__":
    unittest.main()
