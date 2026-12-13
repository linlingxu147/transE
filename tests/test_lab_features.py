"""第二轮重设计 5 项能力的回归测试（不依赖模型/网络/真实窗口）。

覆盖：① 膜样式提取 ② 事件常量 ③ VLM 规格与可用性 ④ 语境术语表注入
⑤ 学习模式词典/生词本。全部 headless 可跑。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np                                       # noqa: E402

from app import dict_zh                                  # noqa: E402
from app.learning import VocabBook, lookup_word          # noqa: E402
from app.models import registry                          # noqa: E402
from app.peek import (PeekRegion, DEFAULT_TRIGGER, normalize_trigger,  # noqa: E402
                      trigger_label, vk_label, extract_style)
from app.supervisor import ScreenSupervisor, pull_window_text  # noqa: E402
from app.translate import TranslateService, TranslationCache   # noqa: E402
from app.uia_events import EV_FOCUS, EV_TEXT, EV_WINDOW  # noqa: E402
from app.overlay import OverlayItem                      # noqa: E402


class TestScreenContext(unittest.TestCase):
    """④ 监督者术语表注入快环：精确命中优先于内置词表。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = TranslationCache(Path(self.tmp.name) / "c.db")
        self.svc = TranslateService(self.cache, use_glossary=True)

    def tearDown(self):
        self.cache.close()
        self.tmp.cleanup()

    def test_ctx_glossary_exact_hit(self):
        self.svc.set_screen_context("酒店预订", "ui", {"Open dates": "可选入住日期"})
        out = self.svc.translate(["Open dates"], "zh")
        self.assertEqual(out[0], "可选入住日期")

    def test_ctx_case_insensitive(self):
        self.svc.set_screen_context(glossary={"Workspace": "工作区"})
        out = self.svc.translate(["workspace"], "zh")
        self.assertEqual(out[0], "工作区")

    def test_clear_context(self):
        self.svc.set_screen_context(glossary={"Xyz": "某"})
        self.svc.set_screen_context()
        self.assertEqual(self.svc.screen_context.get("glossary"), {})

    def test_supervisor_apply_injects(self):
        sup = ScreenSupervisor(self.svc)
        sup._apply({"topic": "团队协作", "register": "ui",
                    "glossary": {"Workspace": "工作区"}})
        self.assertEqual(self.svc.translate(["Workspace"], "zh")[0], "工作区")


class TestLearning(unittest.TestCase):
    """⑤ 学习模式：离线词查询 + 生词本持久化/去重/导出。"""

    def test_lookup_known_word(self):
        # 取词典里确实存在的一个词，避免硬编码释义
        word = next(iter(dict_zh.WORDS))
        self.assertEqual(lookup_word(word), dict_zh.WORDS[word])

    def test_lookup_unknown(self):
        self.assertEqual(lookup_word("zzzqqqxxx"), "")

    def test_vocab_add_dedup_remove(self):
        with tempfile.TemporaryDirectory() as d:
            vb = VocabBook(Path(d) / "v.json")
            self.assertTrue(vb.add("serendipity", "意外发现的美好"))
            self.assertFalse(vb.add("Serendipity", "重复"))   # 大小写去重
            self.assertEqual(len(vb), 1)
            vb2 = VocabBook(Path(d) / "v.json")               # 重新加载持久化
            self.assertEqual(len(vb2), 1)
            vb2.remove("serendipity")
            self.assertEqual(len(vb2), 0)

    def test_vocab_export(self):
        with tempfile.TemporaryDirectory() as d:
            vb = VocabBook(Path(d) / "v.json")
            vb.add("apple", "苹果", "I eat an apple")
            p = vb.export_md(Path(d) / "out.md")
            text = p.read_text("utf-8")
            self.assertIn("apple", text)
            self.assertIn("苹果", text)


class TestFastPath(unittest.TestCase):
    """膜用的 allow_multi=False：不许为一批文字冷启动多语备用引擎。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = TranslationCache(Path(self.tmp.name) / "c2.db")
        self.svc = TranslateService(self.cache, use_glossary=True)
        self.svc.primary = None

    def tearDown(self):
        self.cache.close()
        self.tmp.cleanup()

    def test_no_multi_boot_when_disallowed(self):
        calls = []

        class FakeMulti:
            name = "fake:multi"

            def translate(self, texts, target, source=""):
                return list(texts)

        self.svc._get_multi = lambda: calls.append(1) or FakeMulti()
        self.svc.translate(["こんにちは世界です"], "zh", allow_multi=False)
        self.assertEqual(calls, [])

    def test_multi_allowed_by_default(self):
        calls = []

        class FakeMulti:
            name = "fake:multi"

            def translate(self, texts, target, source=""):
                return ["你好世界" for _ in texts]

        self.svc._get_multi = lambda: calls.append(1) or FakeMulti()
        out = self.svc.translate(["こんにちは世界です"], "zh")
        self.assertEqual(len(calls), 1)
        self.assertEqual(out[0], "你好世界")


class TestRegistry(unittest.TestCase):
    """③ 新模型规格与分类。"""

    def test_vlm_spec(self):
        spec = registry.by_id("paddleocr-vl-1.5")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.kind, "ocr")
        self.assertEqual(spec.runtime, "vlm")
        self.assertEqual(len(spec.files), 3)

    def test_supervisor_spec(self):
        spec = registry.by_id("qwen2.5-1.5b-q4")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.kind, "llm")

    def test_llm_category_present(self):
        kinds = [k for k, *_ in registry.catalog_by_kind()]
        self.assertIn("llm", kinds)


class TestVlmAvailability(unittest.TestCase):
    def test_available_is_bool(self):
        from app import vl_ocr
        self.assertIsInstance(vl_ocr.available(), bool)

    def test_model_dir_resolves(self):
        from app.vl_ocr import _model_dir
        self.assertIsInstance(_model_dir(), Path)


class TestPeekStyle(unittest.TestCase):
    """① 膜样式提取：白底黑字应得到浅背景深字色。"""

    def test_extract_light_bg_dark_fg(self):
        frame = np.full((120, 300, 4), 255, np.uint8)   # 白底 BGRA
        frame[40:70, 30:200, :3] = 20                    # 黑字
        st = extract_style(frame, (30, 40, 170, 30))
        self.assertIsNotNone(st)
        self.assertGreater(sum(st["bg"]), sum(st["fg"]))  # 背景比字色亮
        self.assertGreater(st["font_px"], 0)

    def test_region_dataclass(self):
        item = OverlayItem(rid=0, rect=(0, 0, 10, 10), text="你好",
                           fg=(20, 20, 20), bg=(255, 255, 255), rev=1)
        r = PeekRegion(item=item, words=[("hi", (0, 0, 5, 5))], src="hi")
        self.assertEqual(r.src, "hi")
        self.assertEqual(len(r.words), 1)


class TestTriggerBinding(unittest.TestCase):
    """① 自定义触发键：键盘 VK / 鼠标侧键，坏值必须退回默认。"""

    def test_bad_values_fall_back(self):
        self.assertEqual(normalize_trigger(None), DEFAULT_TRIGGER)
        self.assertEqual(normalize_trigger({}), DEFAULT_TRIGGER)
        self.assertEqual(normalize_trigger({"kind": "key", "vk": 0}), DEFAULT_TRIGGER)
        self.assertEqual(normalize_trigger({"kind": "key", "vk": 999}), DEFAULT_TRIGGER)
        self.assertEqual(normalize_trigger({"kind": "mouse", "button": 7}), DEFAULT_TRIGGER)
        # F8 留给「切换呈现」，不能抢
        self.assertEqual(normalize_trigger({"kind": "key", "vk": 0x77}), DEFAULT_TRIGGER)

    def test_valid_bindings(self):
        self.assertEqual(normalize_trigger({"kind": "mouse", "button": 1}),
                         {"kind": "mouse", "button": 1})
        self.assertEqual(normalize_trigger({"kind": "key", "vk": 0x20}),
                         {"kind": "key", "vk": 0x20})
        # 字符串数字也要能吃下（配置文件手改常见）
        self.assertEqual(normalize_trigger({"kind": "KEY", "vk": "112"}),
                         {"kind": "key", "vk": 112})

    def test_labels(self):
        self.assertEqual(trigger_label({"kind": "key", "vk": 0xA3}), "右 Ctrl")
        self.assertEqual(vk_label(0x70), "F1")
        self.assertEqual(vk_label(0x41), "A")
        self.assertEqual(vk_label(0x07), "VK 0x07")
        self.assertIn("后退", trigger_label({"kind": "mouse", "button": 1}))
        self.assertIn("前进", trigger_label({"kind": "mouse", "button": 2}))

    def test_controller_keeps_binding_without_hooks(self):
        """未启用时不装钩子，但状态要记住改过的键（不碰 Qt，纯状态机）。"""
        from PySide6.QtWidgets import QApplication
        from app.peek import PeekController

        if QApplication.instance() is None:      # 膜是 QWidget，必须有 app
            self.skipTest("无 QApplication")

        class Dummy:
            pass

        c = PeekController(Dummy(), lambda: "zh")
        tr = c.set_trigger({"kind": "mouse", "button": 2})
        self.assertEqual(c.trigger(), tr)
        self.assertIsNone(c._hook)
        self.assertIsNone(c._mouse_hook)
        self.assertFalse(c.capturing())
        c.shutdown()


class TestPeekOrdering(unittest.TestCase):
    """④/① 前台窗口优先排序：膜先译用户正在看的窗口。"""

    def test_inside(self):
        from app.peek import _inside
        box = (100, 100, 500, 400)
        self.assertTrue(_inside((200, 200, 100, 20), box))
        self.assertFalse(_inside((700, 700, 100, 20), box))
        # 只有中心点在框内才算：跨边界的长句不抢优先级
        self.assertFalse(_inside((0, 200, 100, 20), box))

    def test_foreground_rect_shape(self):
        from app.peek import foreground_rect
        r = foreground_rect()
        self.assertTrue(r is None or (len(r) == 4 and r[2] > 0 and r[3] > 0))


class TestEvents(unittest.TestCase):
    """② 事件 ID 常量与空窗口取文兜底。"""

    def test_event_ids(self):
        self.assertEqual(EV_TEXT, 20015)
        self.assertEqual(EV_FOCUS, 20005)
        self.assertEqual(EV_WINDOW, 20016)

    def test_pull_empty_hwnd(self):
        self.assertEqual(pull_window_text(0), "")


if __name__ == "__main__":
    unittest.main()