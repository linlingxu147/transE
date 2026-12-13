"""引擎降级链路的回归测试（对应「截图翻译翻不全」那次事故）。

事故链：llama-server 的 CUDA 后端在推理中途崩了（server-cuda.log 里只有一行
`ggml-cuda.cu:116: CUDA error`）→ 服务层静默掉进词表逐词兜底 → 半成品译文
（`启用integrated terminal`）被写进**主引擎 scope** 的缓存 → 之后引擎恢复正常
也只会读到这些半成品，用户看到的就是"怎么翻都翻不全"。

这里锁住四件事：
1. 兜底不再逐词硬换，未命中就保持原文；
2. 兜底产物绝不写进模型 scope（只进 dict scope）；
3. 引擎没吐出内容时不写缓存，留给下次重试；
4. 崩溃前已经流式拿到的好译文，不被兜底覆盖；llama-server 崩了会就地重启一次。
"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models.llama_server import LlamaServerTranslator  # noqa: E402
from app.translate import DictTranslator, TranslateService, TranslationCache  # noqa: E402


class _BoomPrimary:
    """流式吐出 outputs 后抛异常，模拟 server 中途崩掉。"""

    name = "fake-primary"

    def __init__(self, outputs=None, boom: bool = True):
        self.calls: list[list[str]] = []
        self.outputs = outputs or []
        self.boom = boom

    def translate(self, texts, target="zh", source=None, on_line=None):
        self.calls.append(list(texts))
        if on_line:
            for i, val in enumerate(self.outputs):
                on_line(i, val)
        if self.boom:
            raise RuntimeError("CUDA error")
        return list(self.outputs or texts)


class _EmptyPrimary:
    """引擎活着但这批一个字都没吐出来。"""

    name = "fake-primary"

    def __init__(self):
        self.calls: list[list[str]] = []

    def translate(self, texts, target="zh", source=None, on_line=None):
        self.calls.append(list(texts))
        return [""] * len(texts)


class TestFallbackNeverPoisonsCache(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = TranslationCache(Path(self._tmp.name) / "c.db")

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_dict_fallback_keeps_original(self):
        d = DictTranslator()
        # 整句命中照旧生效
        self.assertEqual(d.translate(["Master Volume"], "zh"), ["主音量"])
        # 未命中保持原文，不再逐词硬换成中英夹生
        self.assertEqual(d.translate(["Enable integrated terminal"], "zh"),
                         ["Enable integrated terminal"])

    def test_engine_crash_keeps_original_and_leaves_model_scope_clean(self):
        primary = _BoomPrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        src = ["Enable integrated terminal", "Dashboard theme"]
        out = svc.translate(src, "zh")
        self.assertEqual(out, src)
        self.assertTrue(svc.degraded)
        self.assertIn("CUDA error", svc.last_error)
        for s in src:
            self.assertIsNone(self.cache.get(s, "zh", primary.name))

    def test_fallback_output_never_lands_in_model_scope(self):
        """兜底救回的整句术语也不能顶着模型的名字进缓存。

        这是事故里最毒的一环：半成品被写进 `local:hymt3-…` 的 scope，引擎恢复
        后也只读到它，用户怎么切模型都翻不全。兜底产物只能进 dict scope。
        """
        primary = _BoomPrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=False,
                               use_glossary=False)
        out = svc.translate(["Save and Exit"], "zh")
        self.assertEqual(out, ["保存并退出"])            # 词表仍能救回整句术语
        self.assertIsNone(self.cache.get("Save and Exit", "zh", primary.name))
        self.assertEqual(self.cache.get("Save and Exit", "zh", "dict"), "保存并退出")

    def test_streamed_lines_survive_a_later_crash(self):
        primary = _BoomPrimary(outputs=["已译好的第一行"])
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        seen: list[tuple[int, str]] = []
        out = svc.translate(["First line here", "Second line here"], "zh",
                            on_line=lambda i, v: seen.append((i, v)))
        self.assertEqual(out[0], "已译好的第一行")     # 崩溃前拿到的不被兜底盖掉
        self.assertEqual(out[1], "Second line here")
        self.assertEqual(seen, [(0, "已译好的第一行")])

    def test_empty_engine_output_is_not_cached(self):
        primary = _EmptyPrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        src = ["Some untranslated label"]
        self.assertEqual(svc.translate(src, "zh"), src)
        self.assertIsNone(self.cache.get(src[0], "zh", primary.name))
        svc.translate(src, "zh")                        # 第二次仍会真的去问引擎
        self.assertEqual(len(primary.calls), 2)

    def test_glossary_hits_still_cached_under_model_scope(self):
        primary = _BoomPrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        self.assertEqual(svc.translate(["Master Volume"], "zh"), ["主音量"])
        self.assertEqual(self.cache.get("Master Volume", "zh", primary.name), "主音量")

    def test_builtin_dict_hits_before_the_engine(self):
        """词表里有标准答案的短词，不该再交给模型。

        `Glossary.hit` 内部就是 `dict_zh.lookup_phrase`，所以"内置词表优先"
        是靠它兑现的。这里锁住行为本身：模型一次都不该被调用——否则一旦有人
        把 Glossary 里的 lookup_phrase 当成冗余删掉，短词会立刻退回模型自由
        发挥（实测 `Graphics Quality` 会被合成成"画质质量"）。
        """
        primary = _EmptyPrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        self.assertEqual(svc.translate(["Graphics Quality"], "zh"), ["画质"])
        self.assertEqual(primary.calls, [])          # 根本没走模型

    def test_dict_hit_does_not_hijack_non_zh_target(self):
        """内置词表只有英→中；翻成英文时不能拿中文答案顶上。"""
        primary = _EmptyPrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        svc.translate(["Master Volume"], "en")
        self.assertEqual(primary.calls, [["Master Volume"]])

    def test_ocr_noise_breaks_exact_term_match(self):
        """精确匹配对 OCR 噪声零容忍——这才是"画质"变成"画质质量"的真实原因。

        词表只做 `strip().lower().rstrip(".:!?")`，中间多一个空格、尾部多一个
        符号就落空，然后交给模型自由发挥。这条测试把现状钉住：要修必须动
        lookup_phrase 的归一化，不能靠改优先级。
        """
        svc = TranslateService(self.cache, primary=_EmptyPrimary(), auto_lang=False)
        self.assertEqual(svc.glossary.hit("Graphics Quality", "zh"), "画质")
        for noisy in ("Graphics  Quality", "Graphics Quality ▲", "Graphics|Quality"):
            self.assertIsNone(svc.glossary.hit(noisy, "zh"), noisy)


class _FakeProc:
    def __init__(self, alive: bool):
        self._alive = alive

    def poll(self):
        return None if self._alive else 1

    def terminate(self):
        self._alive = False

    def wait(self, timeout=None):
        return 0


def _bare_translator(alive: bool) -> LlamaServerTranslator:
    """绕开真实启动，只测 translate() 的自愈逻辑。"""
    t = LlamaServerTranslator.__new__(LlamaServerTranslator)
    t._lock = threading.RLock()
    t._proc = _FakeProc(alive)
    t._log = None
    t._closed = False
    t._fails = 0
    t._bad = set()
    t._boot_timeout = 1.0
    t.backend = "cuda"
    t.last_ms = 0.0
    t.spec = SimpleNamespace(id="hymt3-1.8b-q4")
    return t


class TestLlamaServerSelfHeal(unittest.TestCase):

    def test_dead_process_reboots_then_translates(self):
        t = _bare_translator(alive=False)
        seen = {"reboot": 0}

        def fake_reboot():
            seen["reboot"] += 1
            t._proc = _FakeProc(True)
            return True

        t._reboot = fake_reboot
        t._run_batch = lambda texts, target, fire=None: ["甲"] * len(texts)
        self.assertEqual(t.translate(["A"], "zh"), ["甲"])
        self.assertEqual(seen["reboot"], 1)

    def test_request_failure_retries_once_without_reboot(self):
        t = _bare_translator(alive=True)
        runs = {"n": 0}

        def fake_run(texts, target, fire=None):
            runs["n"] += 1
            if runs["n"] == 1:
                raise RuntimeError("boom")
            return ["甲"] * len(texts)

        t._run_batch = fake_run
        t._reboot = lambda: (_ for _ in ()).throw(AssertionError("进程活着不该重启"))
        self.assertEqual(t.translate(["A"], "zh"), ["甲"])
        self.assertEqual(runs["n"], 2)

    def test_two_consecutive_failures_raise(self):
        t = _bare_translator(alive=True)
        t._run_batch = mock.Mock(side_effect=RuntimeError("boom"))
        t._reboot = lambda: False
        with self.assertRaises(RuntimeError):
            t.translate(["A"], "zh")
        self.assertEqual(t._run_batch.call_count, 2)

    def test_reboot_skips_the_crashed_backend(self):
        t = _bare_translator(alive=False)
        booted: list[str] = []

        def fake_boot(spec, exe_dir, ngl, timeout):
            booted.append(exe_dir.name)
            if exe_dir.name == "bin-cuda":
                raise RuntimeError("CUDA error")
            t._proc = _FakeProc(True)

        t._boot = fake_boot
        t._bad.add("cuda")
        cands = [("cuda", Path("bin-cuda"), 99), ("cpu", Path("bin"), 0)]
        with mock.patch("app.models.llama_server.backends", return_value=cands):
            t._boot_any()
        self.assertEqual(booted, ["bin"])          # 崩过的 CUDA 后端不再试
        self.assertEqual(t.backend, "cpu")


if __name__ == "__main__":
    unittest.main(verbosity=2)
