"""审阅后补充的回归测试。

覆盖：缓存/术语/降级链路、LLM 响应校验、ScreenDoc 生命周期、差分与
文本过滤、本地桥接的 HTTP 边界、引擎切换竞态、gametrans 全流程与
补丁安全、语音线程停止语义。全部不依赖真实窗口、模型或网络。
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PySide6.QtCore import QRect, QRectF, Qt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import audio  # noqa: E402
from app import ui_lab as ui_lab_module  # noqa: E402
from app import voice as voice_mod  # noqa: E402
from app.bridge import (  # noqa: E402
    DEFAULT_PORT, PINNED_EXTENSION_ID, PINNED_EXTENSION_ORIGIN, BridgeServer,
    bridge_port, extension_origins,
)
from app.models.engine_manager import EngineManager  # noqa: E402
from app.store import RegionStore  # noqa: E402
from app.translate import (  # noqa: E402
    LLMTranslator, TranslateService, TranslationCache, degenerate,
)
from app.vision import (  # noqa: E402
    TextBlock, TileDiffer, group_lines, looks_like_code, should_translate,
)
from app.voice import VoiceService  # noqa: E402
from tools.gametrans.guard import check, repair  # noqa: E402
from tools.gametrans.project import Project  # noqa: E402
from tools.gametrans.translator import StubTranslator  # noqa: E402


class _FakePrimary:
    name = "fake-primary"

    def __init__(self, outputs=None):
        self.calls: list[list[str]] = []
        self.outputs = outputs or []

    def translate(self, texts, target="zh", source=None, on_line=None):
        self.calls.append(list(texts))
        if on_line and self.outputs:
            for i, val in enumerate(self.outputs):
                on_line(i, val)
        return list(self.outputs or texts)


class _FakeGlossary:
    def hit(self, text, target="zh"):
        return "主音量" if text == "Master Volume" else None


class TestCacheAndTranslate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = TranslationCache(Path(self.tmp.name) / "cache.db")

    def tearDown(self):
        self.cache.close()
        self.tmp.cleanup()

    def test_cache_scope_and_normalization(self):
        self.cache.put("  Open   Settings ", "zh", "打开设置", scope="m1")
        self.assertEqual(self.cache.get("open settings", "zh", "m1"), "打开设置")
        self.assertIsNone(self.cache.get("open settings", "zh", "m2"))
        self.assertIsNone(self.cache.get("open settings", "en", "m1"))
        self.assertEqual(self.cache.size(), 1)
        self.assertAlmostEqual(self.cache.hit_rate, 1 / 3)

    def test_service_chain_glossary_cache_and_primary(self):
        primary = _FakePrimary(["多年来没有人从北方回来。"])
        svc = TranslateService(self.cache, primary=primary, glossary=_FakeGlossary(),
                               auto_lang=False)
        texts = ["Master Volume", "Nobody has returned from the northern pass in years."]
        out = svc.translate(texts, "zh")
        self.assertEqual(out[0], "主音量")
        self.assertEqual(out[1], "多年来没有人从北方回来。")
        self.assertEqual(primary.calls, [[texts[1]]])   # 术语命中不进模型
        out2 = svc.translate(texts, "zh")
        self.assertEqual(out2, out)
        self.assertEqual(len(primary.calls), 1)        # 二次全部走缓存

    def test_auto_lang_skip_does_not_call_primary(self):
        primary = _FakePrimary()
        svc = TranslateService(self.cache, primary=primary, auto_lang=True)
        self.assertEqual(svc.translate(["你好，世界"], "zh"), ["你好，世界"])
        self.assertEqual(primary.calls, [])

    def test_degenerate_output_not_cached_or_rendered(self):
        primary = _FakePrimary(["质质质量"])
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        out = svc.translate(["Texture Quality"], "zh")[0]
        self.assertNotEqual(out, "质质质量")
        cached = self.cache.get("Texture Quality", "zh", primary.name)
        self.assertIsNotNone(cached)
        self.assertNotEqual(cached, "质质质量")
        self.assertTrue(degenerate("Texture Quality", "质质质量", "zh"))

    def test_streaming_callback_receives_all_lines(self):
        primary = _FakePrimary(["甲", "乙"])
        seen: list[tuple[int, str]] = []
        svc = TranslateService(self.cache, primary=primary, auto_lang=False)
        svc.translate(["A", "B"], "zh", on_line=lambda i, v: seen.append((i, v)))
        self.assertEqual(seen, [(0, "甲"), (1, "乙")])

    def _fake_urlopen(self, payload):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = payload.encode("utf-8")
        return mock.patch("app.translate.urllib.request.urlopen", return_value=resp)

    def test_llm_response_ids_and_fences(self):
        llm = LLMTranslator("http://127.0.0.1:1/v1", "k", "m")
        good = {"choices": [{"message": {"content": json.dumps({"segments": [
            {"id": "s0", "text": "甲"}, {"id": "s1", "text": "乙"}]})}}]}
        with self._fake_urlopen(json.dumps(good)):
            self.assertEqual(llm.translate(["A", "B"]), ["甲", "乙"])
        swapped = {"choices": [{"message": {"content": json.dumps({"segments": [
            {"id": "s1", "text": "甲"}, {"id": "s0", "text": "乙"}]})}}]}
        with self._fake_urlopen(json.dumps(swapped)):
            with self.assertRaises(ValueError):
                llm.translate(["A", "B"])
        # 不带 id 的旧端点仍按位置对齐；只有围栏时不抛 IndexError
        no_id = {"choices": [{"message": {"content": json.dumps({"segments": [
            {"text": "甲"}, {"text": "乙"}]})}}]}
        with self._fake_urlopen(json.dumps(no_id)):
            self.assertEqual(llm.translate(["A", "B"]), ["甲", "乙"])
        fence = {"choices": [{"message": {"content": "```"}}]}
        with self._fake_urlopen(json.dumps(fence)):
            with self.assertRaises(ValueError):
                llm.translate(["A"])


class TestRegionStore(unittest.TestCase):
    def _region(self, store, text="Open Settings", rect=(100, 100, 160, 24)):
        pending = store.replace_rect(rect, [TextBlock(rect=rect, text=text)])
        return pending[0]

    def test_rev_guard_and_content_reuse(self):
        st = RegionStore()
        r = self._region(st)
        self.assertEqual(r.rev, 1)
        self.assertIsNone(st.apply_translation(r.rid, 0, "过期"))
        self.assertIsNotNone(st.apply_translation(r.rid, r.rev, "打开设置"))
        self.assertEqual(st.snapshot()[0].tgt, "打开设置")
        self.assertEqual(st.replace_rect(r.rect, [TextBlock(rect=r.rect, text=r.src)]), [])
        self.assertEqual(st.snapshot()[0].tgt, "打开设置")

    def test_changed_text_bumps_rev(self):
        st = RegionStore()
        r = self._region(st)
        pending = st.replace_rect(r.rect, [TextBlock(rect=r.rect, text="Save Game")])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].rev, 2)

    def test_shift_all_bounds_and_noop(self):
        st = RegionStore()
        self._region(st, rect=(90, 90, 20, 20))
        self.assertFalse(st.shift_all(0, 0, (320, 200)))
        self.assertTrue(st.shift_all(250, 0, (320, 200)))
        self.assertEqual(len(st), 0)

    def test_full_frame_removes_ghost(self):
        st = RegionStore()
        r = self._region(st)
        st.apply_translation(r.rid, r.rev, "打开设置")
        st.replace_rect((0, 0, 320, 200), [], full_frame=True)
        self.assertEqual(len(st), 0)

    def test_rematched_region_clears_stale(self):
        """下一轮 OCR 确认内容还在原位：区域必须复活。

        stale 区域在覆盖层里是被隐藏的。重新匹配上却不清 stale，译文就永久
        消失（hover 引起的重分组最容易触发）。
        """
        st = RegionStore()
        r = self._region(st)
        st.apply_translation(r.rid, r.rev, "打开设置")
        st.replace_rect(r.rect, [])                    # 这轮脏区没识别出块 → 标 stale
        self.assertTrue(st.snapshot()[0].meta.get("stale"))
        st.replace_rect(r.rect, [TextBlock(rect=r.rect, text=r.src)])
        self.assertNotIn("stale", st.snapshot()[0].meta)
        self.assertNotIn("stale_n", st.snapshot()[0].meta)

    def test_rematched_region_gets_fresh_grace_round(self):
        """stale_n 只增不清：复活后再缺一轮会被立刻撤下，宽限轮形同虚设。"""
        st = RegionStore()
        r = self._region(st)
        st.replace_rect(r.rect, [])                    # stale_n = 1
        moved = (r.rect[0] + 20, r.rect[1], r.rect[2], r.rect[3])
        st.replace_rect(moved, [TextBlock(rect=moved, text=r.src)])   # 重新匹配上
        st.replace_rect(moved, [])                    # 再缺一轮：应重新宽限
        self.assertEqual(len(st), 1)

    def test_translation_resets_grace_counter(self):
        """新译文就绪说明这块还活着，宽限计数要从头算。"""
        st = RegionStore()
        r = self._region(st)
        st.replace_rect(r.rect, [])                    # stale_n = 1
        st.apply_translation(r.rid, r.rev, "打开设置")
        st.replace_rect(r.rect, [])
        self.assertEqual(len(st), 1)


class TestVision(unittest.TestCase):
    def test_tile_differ_first_same_and_changed(self):
        d = TileDiffer()
        frame = np.zeros((180, 320, 4), dtype=np.uint8)
        self.assertEqual(len(d.compute(frame)), 1)
        self.assertEqual(d.compute(frame), [])
        changed = frame.copy()
        changed[20:140, 40:280, :3] = 255
        self.assertTrue(d.compute(changed))

    def test_confirm_frames_filters_transient_change(self):
        d = TileDiffer(confirm_frames=2)
        frame = np.zeros((180, 320, 4), dtype=np.uint8)
        d.compute(frame)
        d.compute(frame)                       # 稳定基线
        flash = frame.copy()
        flash[20:140, 40:280, :3] = 255
        self.assertEqual(d.compute(flash), [])  # 单帧闪光被滤掉
        self.assertEqual(d.compute(frame), [])

    def test_filters_and_grouping(self):
        self.assertTrue(should_translate("Open Settings", "zh"))
        self.assertFalse(should_translate("设置", "zh"))
        self.assertFalse(should_translate("HP", "zh"))
        self.assertFalse(should_translate("12345", "zh"))
        self.assertTrue(looks_like_code('max_count = 10'))
        self.assertFalse(looks_like_code("Open settings now"))
        blocks = [TextBlock(rect=(10, 10, 40, 12), text="Open"),
                  TextBlock(rect=(52, 10, 60, 12), text="Settings")]
        self.assertEqual(len(group_lines(blocks)), 1)
        far = [TextBlock(rect=(10, 10, 40, 12), text="Open"),
               TextBlock(rect=(600, 10, 60, 12), text="Settings")]
        self.assertEqual(len(group_lines(far)), 2)


class _FakeTranslateService:
    target_lang = "zh"
    last_engine = "stub"

    def __init__(self):
        self.cache = SimpleNamespace(size=lambda: 7)

    def translate(self, texts, target="zh"):
        return [f"译:{t}" for t in texts]


class TestBridge(unittest.TestCase):
    def setUp(self):
        self.srv = BridgeServer(_FakeTranslateService(), lambda: {"engine": "stub"},
                                port=0, mode="test", target_lang="zh")
        self.srv.start()
        self.port = self.srv._httpd.server_address[1]

    def tearDown(self):
        self.srv.stop()

    def _conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def _post(self, body, origin=None, conn=None):
        c = conn or self._conn()
        headers = {"Content-Type": "application/json"}
        if origin is not None:
            headers["Origin"] = origin
        c.request("POST", "/translate", body=body, headers=headers)
        r = c.getresponse()
        data = r.read().decode("utf-8")
        return r, data, c

    def test_health_and_translate(self):
        c = self._conn()
        c.request("GET", "/health")
        r = c.getresponse()
        info = json.loads(r.read())
        self.assertEqual(r.status, 200)
        self.assertTrue(info["ok"])
        self.assertEqual(info["cache_entries"], 7)
        r, data, c = self._post(
            json.dumps({"texts": ["Hello"], "target": "zh"}),
            origin=PINNED_EXTENSION_ORIGIN, conn=c)
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(data)["results"], ["译:Hello"])
        c.close()

    def test_rejections_close_connection(self):
        body = json.dumps({"texts": ["Hello"], "target": "zh"})
        r, _, c = self._post(body, origin="https://evil.example")
        self.assertEqual(r.status, 403)
        self.assertIn("close", r.getheader("Connection", "").lower())
        c.close()
        r, _, c = self._post("x" * ((1 << 20) + 16),
                             origin=PINNED_EXTENSION_ORIGIN)
        self.assertEqual(r.status, 413)
        c.close()
        r, _, c = self._post(json.dumps({"texts": []}),
                             origin=PINNED_EXTENSION_ORIGIN)
        self.assertEqual(r.status, 400)
        c.close()
        c = self._conn()
        c.request("OPTIONS", "/translate")
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 403)
        c.close()

    def test_only_pinned_origin_allowed(self):
        body = json.dumps({"texts": ["Hello"], "target": "zh"})
        rejected = [
            None, "null", "https://evil.example",
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "chrome-extension://",
            "moz-extension://11111111-2222-3333-4444-555555555555",
        ]
        for origin in rejected:
            with self.subTest(origin=origin):
                r, _, c = self._post(body, origin=origin)
                self.assertEqual(r.status, 403)
                c.close()

    def test_health_rejects_foreign_host(self):
        """DNS 重绑定：攻击者页面让 127.0.0.1 变成"自己的源"，
        没有 CORS 头也拦不住它读 /health。Host 必须是回环地址。"""
        c = self._conn()
        c.request("GET", "/health", headers={"Host": "evil.example"})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 403)
        c.close()
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            with self.subTest(host=host):
                c = self._conn()
                c.request("GET", "/health", headers={"Host": host})
                r = c.getresponse()
                r.read()
                self.assertEqual(r.status, 200)
                c.close()

    def test_validation_survives_python_optimize(self):
        """校验不能靠 assert：python -O / PYTHONOPTIMIZE 下 assert 整条消失，
        超限批次会直接喂给翻译引擎。"""
        script = (
            "import http.client, json, sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from app.bridge import BridgeServer, PINNED_EXTENSION_ORIGIN\n"
            "class _Svc:\n"
            "    target_lang = 'zh'\n"
            "    last_engine = 'stub'\n"
            "    def __init__(self):\n"
            "        self.cache = type('C', (), {'size': staticmethod(lambda: 0)})()\n"
            "    def translate(self, texts, target='zh'):\n"
            "        return ['x'] * len(texts)\n"
            "srv = BridgeServer(_Svc(), lambda: {}, port=0, mode='test', target_lang='zh')\n"
            "srv.start()\n"
            "port = srv._httpd.server_address[1]\n"
            "c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)\n"
            "body = json.dumps({'texts': ['a'] * 200, 'target': 'zh'})\n"
            "c.request('POST', '/translate', body=body,\n"
            "          headers={'Origin': PINNED_EXTENSION_ORIGIN})\n"
            "r = c.getresponse(); r.read()\n"
            "print(r.status)\n"
            "srv.stop()\n"
        )
        proc = subprocess.run([sys.executable, "-O", "-c", script],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], "400")

    def test_extra_origin_whitelist(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            origins = extension_origins({
                "bridge_extension_origins":
                    " moz-extension://uuid-1 , https://evil, chrome-extension://other/ ",
            })
        self.assertIn(PINNED_EXTENSION_ORIGIN, origins)
        self.assertIn("moz-extension://uuid-1", origins)
        self.assertIn("chrome-extension://other", origins)
        self.assertNotIn("https://evil", origins)
        with mock.patch.dict(
                "os.environ",
                {"TRANSE_BRIDGE_EXTENSION_ORIGINS": "moz-extension://env-uuid"},
                clear=True):
            self.assertIn("moz-extension://env-uuid",
                          extension_origins({"bridge_extension_origins":
                                             "moz-extension://cfg-uuid"}))

    def test_manifest_key_matches_pinned_id(self):
        manifest = json.loads((ROOT / "extension" / "manifest.json")
                              .read_text(encoding="utf-8"))
        der = base64.b64decode(manifest["key"])
        digest = hashlib.sha256(der).digest()[:16]
        ext_id = "".join(chr(ord("a") + (b >> 4)) + chr(ord("a") + (b & 15))
                         for b in digest)
        self.assertEqual(ext_id, PINNED_EXTENSION_ID)

    def test_port_validation(self):
        with mock.patch.dict("os.environ", {"TRANSE_BRIDGE_PORT": "70000"}):
            self.assertEqual(bridge_port({}), DEFAULT_PORT)
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(bridge_port({"bridge_port": "1234"}), 1234)
            self.assertEqual(bridge_port({"bridge_port": 0}), DEFAULT_PORT)


class TestEngineManager(unittest.TestCase):
    def test_builtin_selection_invalidates_pending_load(self):
        mgr = EngineManager()
        fake = SimpleNamespace(id="m1", name="M1", builtin=False, runtime="marian_onnx",
                               installed=True, kind="nmt")
        builtin = SimpleNamespace(id="dict-zh", name="词表", builtin=True,
                                  runtime="builtin", installed=True, kind="nmt")
        started, release = threading.Event(), threading.Event()

        def fake_load(spec):
            started.set()
            release.wait(3)
            return SimpleNamespace(name=f"local:{spec.id}", spec=spec)

        specs = {"m1": fake, "dict-zh": builtin}
        with mock.patch("app.models.engine_manager.by_id", side_effect=lambda x: specs.get(x)), \
                mock.patch("app.models.nmt_onnx.load_local", side_effect=fake_load):
            mgr.load_async("m1")
            self.assertTrue(started.wait(2))
            mgr.load_async("dict-zh")     # 用户中途改选词表
            release.set()
            time.sleep(0.3)
        self.assertEqual(mgr.spec.id, "dict-zh")
        self.assertIsNone(mgr.engine)

    def test_stale_worker_closes_the_engine_it_loaded(self):
        mgr = EngineManager()
        fake = SimpleNamespace(id="m1", name="M1", builtin=False, runtime="marian_onnx",
                               installed=True, kind="nmt")
        builtin = SimpleNamespace(id="dict-zh", name="词表", builtin=True,
                                  runtime="builtin", installed=True, kind="nmt")
        started, release = threading.Event(), threading.Event()
        closed: list[str] = []

        def fake_load(spec):
            started.set()
            release.wait(3)
            return SimpleNamespace(name=f"local:{spec.id}", spec=spec,
                                   close=lambda: closed.append(spec.id))

        specs = {"m1": fake, "dict-zh": builtin}
        with mock.patch("app.models.engine_manager.by_id", side_effect=lambda x: specs.get(x)), \
                mock.patch("app.models.nmt_onnx.load_local", side_effect=fake_load):
            mgr.load_async("m1")
            self.assertTrue(started.wait(2))
            mgr.load_async("dict-zh")     # 用户中途改选词表
            release.set()
            time.sleep(0.3)
        # 过期 worker 加载出来的引擎没人接手：GGUF 是子进程，不关就成了孤儿
        self.assertEqual(closed, ["m1"])


class TestGametrans(unittest.TestCase):
    def test_guard_placeholders_and_repair_counts(self):
        bad = check("Have {0} %s", "有 {0}")
        self.assertFalse(bad.ok)
        self.assertIn("reject", bad.severity)
        self.assertTrue(check("Have {0} %s", "有 {0} %s").ok)
        fixed, notes = repair("<color=#fff>Hi</color>", "你好<color=#fff>")
        self.assertEqual(fixed, "你好<color=#fff></color>")
        self.assertTrue(notes)
        src = "<b>A</b><b>B</b><b>C</b>"
        fixed, _ = repair(src, "<b>甲</b><b>乙<b>丙")
        self.assertEqual(fixed.count("</b>"), src.count("</b>"))

    def test_extract_translate_build_apply_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "game"
            (root / "data").mkdir(parents=True)
            (root / "data" / "strings.json").write_text(
                json.dumps({"ui": {"start": "Start Game", "quit": "Quit Game"}}),
                encoding="utf-8")
            (root / "data" / "lang.csv").write_text(
                "key,en\nstart,Start Game\nquit,Quit Game\n", encoding="utf-8")
            original = (root / "data" / "strings.json").read_text(encoding="utf-8")
            work = Path(td) / "work"
            proj = Project(root, work)
            units = proj.extract()
            self.assertGreaterEqual(len(units), 4)
            proj.translate(StubTranslator())
            report = proj.validate()
            self.assertTrue(report["gate_ok"])
            zip_path = proj.build()
            written, skipped = proj.apply(zip_path)
            self.assertGreater(written, 0)
            self.assertEqual(skipped, 0)
            self.assertIn("[译]", (root / "data" / "strings.json").read_text(encoding="utf-8"))
            self.assertEqual(proj.restore(), 2)
            self.assertEqual((root / "data" / "strings.json").read_text(encoding="utf-8"),
                             original)

    def test_empty_build_and_zip_slip_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "game"
            root.mkdir()
            work = Path(td) / "work"
            work.mkdir()
            (work / "units.jsonl").write_text("", encoding="utf-8")
            proj = Project(root, work)
            zip_path = proj.build()              # 没有译文也要能打包
            self.assertTrue(zip_path.is_file())

            evil = Path(td) / "evil.zip"
            import zipfile
            with zipfile.ZipFile(evil, "w") as z:
                z.writestr("manifest.json", json.dumps({"files": [
                    {"rel": "../escaped.txt", "sha256_before": "x", "sha256_after": "y"}]}))
                z.writestr("../escaped.txt", "bad")
            with self.assertRaises(ValueError):
                proj.apply(evil)
            self.assertFalse((Path(td) / "escaped.txt").exists())


class TestPipelineRestart(unittest.TestCase):
    def test_restart_invalidates_stale_jobs(self):
        from app.pipeline import Pipeline, _FrameJob, _TextJob

        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            with mock.patch("app.pipeline.OcrEngine", return_value=object()):
                p = Pipeline(cache)
                p._ocr_q.put_nowait(_FrameJob([], np.zeros((2, 2, 4), np.uint8), 0))
                p._tx_q.put_nowait(_TextJob(1, 1, "old"))
                p.start(None, 1.0)
                self.assertEqual(p._epoch, 1)
                self.assertTrue(p._ocr_q.empty())
                self.assertTrue(p._tx_q.empty())
                p.stop()
            cache.close()


class TestPipelineShutdown(unittest.TestCase):
    """捕获线程没退干净时，stop() 不能动抓屏器（删 DIB = use-after-free）。"""

    @staticmethod
    def _fake_capturer_cls(grabbed, release, closed):
        import numpy as _np

        class FakeCapturer:
            def __init__(self, w, h, hwnd=None):
                self.width, self.height = w, h

            def grab(self, x, y):
                grabbed.set()
                release.wait(5)          # 卡在抓屏里，join 等不到
                return _np.zeros((self.height, self.width, 4), _np.uint8)

            def close(self):
                closed.append(1)

        return FakeCapturer

    def test_stop_does_not_close_capturer_under_live_capture_thread(self):
        import app.pipeline as pl

        grabbed, release = threading.Event(), threading.Event()
        closed: list[int] = []
        fake = self._fake_capturer_cls(grabbed, release, closed)

        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            p = None
            try:
                with mock.patch.object(pl, "OcrEngine", return_value=object()), \
                        mock.patch.object(pl, "ScreenCapturer", fake), \
                        mock.patch.object(pl, "get_window_rect",
                                          return_value=(0, 0, 640, 480)):
                    p = pl.Pipeline(cache)
                    p.start(1234, 1.0)
                    self.assertTrue(grabbed.wait(3))
                    p.stop()                    # 捕获线程还卡在 grab 里
                    self.assertEqual(closed, [], "抓屏线程还在读 DIB 就把它删了")
                    release.set()
                    time.sleep(0.4)
                    self.assertEqual(closed, [1], "捕获线程退出时没自己收尾")
            finally:
                release.set()
                if p is not None:
                    p.stop()
                cache.close()

    def test_stale_capture_thread_does_not_join_next_session(self):
        import app.pipeline as pl

        grabbed, release = threading.Event(), threading.Event()
        closed: list[int] = []
        fake = self._fake_capturer_cls(grabbed, release, closed)

        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            p = None
            try:
                with mock.patch.object(pl, "OcrEngine", return_value=object()), \
                        mock.patch.object(pl, "ScreenCapturer", fake), \
                        mock.patch.object(pl, "get_window_rect",
                                          return_value=(0, 0, 640, 480)):
                    p = pl.Pipeline(cache)
                    p.start(1234, 1.0)
                    self.assertTrue(grabbed.wait(3))
                    first = [t for t in p._threads if t.name == "capture"][0]
                    p.stop()
                    p.start(1234, 1.0)          # 新一轮
                    release.set()
                    first.join(timeout=3)
                    self.assertFalse(first.is_alive(), "上一轮的捕获线程混进了新一轮")
            finally:
                release.set()
                if p is not None:
                    p.stop()
                cache.close()


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None):
        self._body, self._pos = body, 0
        self.status = status
        self.headers = headers or {}

    def read(self, n: int) -> bytes:
        chunk = self._body[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestModelDownload(unittest.TestCase):
    """半截文件不能当完整：传输不完整要报错，遗留的半截文件要重下。"""

    @staticmethod
    def _spec(td: str):
        from app.models.registry import FileSpec

        fspec = FileSpec("model.bin", "model.bin", 1000)
        return SimpleNamespace(id="m", builtin=False, dir=Path(td) / "m",
                               files=[fspec],
                               url=lambda f: "https://example.invalid/model.bin"), fspec

    def test_truncated_transfer_is_rejected(self):
        from app.models import download as dl

        with tempfile.TemporaryDirectory() as td:
            spec, fspec = self._spec(td)
            dest = spec.dir / fspec.local
            # 服务端说 1000 字节，连接中途断了只给到 600
            resp = _FakeResp(b"x" * 600, headers={"Content-Length": "1000"})
            with mock.patch.object(dl, "_open", return_value=resp), \
                    mock.patch.object(dl, "RETRY_BACKOFF", ()):
                with self.assertRaises(RuntimeError):
                    dl._fetch(spec, fspec, dest, threading.Event(), lambda *a: None)
            self.assertFalse(dest.exists(), "半截文件被当成完整文件落盘了")

    def test_truncated_leftover_is_downloaded_again(self):
        from app.models import download as dl

        with tempfile.TemporaryDirectory() as td:
            spec, fspec = self._spec(td)
            spec.dir.mkdir(parents=True)
            (spec.dir / fspec.local).write_bytes(b"x" * 100)   # 上次留下的半截文件
            fetched: list[str] = []

            def fake_fetch(_spec, f, dest, cancel, cb):
                fetched.append(f.local)
                dest.write_bytes(b"x" * f.size)

            with mock.patch.object(dl, "_fetch", side_effect=fake_fetch):
                dl.download_model(spec, threading.Event())

            self.assertEqual(fetched, ["model.bin"])

    def test_complete_leftover_is_skipped(self):
        from app.models import download as dl

        with tempfile.TemporaryDirectory() as td:
            spec, fspec = self._spec(td)
            spec.dir.mkdir(parents=True)
            (spec.dir / fspec.local).write_bytes(b"x" * 1000)
            fetched: list[str] = []

            with mock.patch.object(dl, "_fetch",
                                   side_effect=lambda *a: fetched.append("x")):
                dl.download_model(spec, threading.Event())

            self.assertEqual(fetched, [])

    def test_installed_rejects_truncated_weight(self):
        from app.models.registry import FileSpec, ModelSpec

        with tempfile.TemporaryDirectory() as td:
            spec = ModelSpec(id="m", name="M", kind="nmt", src="en", tgt="zh",
                             runtime="marian_onnx", quant="int8", speed=3, quality=3,
                             license="MIT",
                             files=[FileSpec("model.bin", "model.bin", 1000)])
            with mock.patch.dict(os.environ, {"TRANSE_MODELS_DIR": td}):
                spec.dir.mkdir(parents=True)
                (spec.dir / "model.bin").write_bytes(b"x" * 100)
                self.assertFalse(spec.installed)
                self.assertEqual([f.local for f in spec.missing_files()], ["model.bin"])
                (spec.dir / "model.bin").write_bytes(b"x" * 1000)
                self.assertTrue(spec.installed)
                self.assertEqual(spec.missing_files(), [])

    def test_sha256_mismatch_rejects_and_deletes(self):
        """声明了哈希就必须核对：截断/换包的权重不能落成"已安装"。

        以前这段校验没有任何 spec 声明过 sha256，等于死代码；现在至少
        这条路径有测试盯着，补哈希时不会悄悄失效。
        """
        from app.models import download as dl

        with tempfile.TemporaryDirectory() as td:
            spec, fspec = self._spec(td)
            fspec.sha256 = "0" * 64
            dest = spec.dir / fspec.local
            resp = _FakeResp(b"x" * 1000, headers={"Content-Length": "1000"})
            with mock.patch.object(dl, "_open", return_value=resp), \
                    mock.patch.object(dl, "RETRY_BACKOFF", ()):
                with self.assertRaises(RuntimeError):
                    dl._fetch(spec, fspec, dest, threading.Event(), lambda *a: None)
            self.assertFalse(dest.exists(), "哈希不匹配的文件落盘了")
            self.assertFalse(dest.with_suffix(dest.suffix + ".part").exists(),
                             "哈希不匹配还留着 .part，下次会接着用")

    def test_sha256_match_installs(self):
        from app.models import download as dl

        with tempfile.TemporaryDirectory() as td:
            spec, fspec = self._spec(td)
            body = b"x" * 1000
            fspec.sha256 = hashlib.sha256(body).hexdigest()
            dest = spec.dir / fspec.local
            resp = _FakeResp(body, headers={"Content-Length": "1000"})
            with mock.patch.object(dl, "_open", return_value=resp), \
                    mock.patch.object(dl, "RETRY_BACKOFF", ()):
                dl._fetch(spec, fspec, dest, threading.Event(), lambda *a: None)
            self.assertEqual(dest.read_bytes(), body)


class _DroppingCap:
    """模拟采集跟不上：每次取帧都再丢几帧（对应识别/翻译占住工作线程）。"""

    def __init__(self):
        self.dropped = 0
        self._frame = np.zeros(480, dtype=np.float32)

    def start(self):
        pass

    def drain(self, max_frames=64):
        self.dropped += 3
        return [self._frame]

    def stop(self):
        pass


class TestVoiceDrops(unittest.TestCase):
    def test_dropped_frames_are_reported(self):
        """队列满就丢帧，丢了却不说：用户只会看到"话被吞了一半"。"""
        svc = VoiceService({}, lambda: None, lambda: None)
        notices: list[str] = []
        # 没有事件循环时跨线程信号会被排队丢弃，这里强制直连
        svc.notice.connect(notices.append, Qt.DirectConnection)
        cap = _DroppingCap()
        with mock.patch.object(svc, "_asr_engine", return_value=object()), \
                mock.patch.object(svc, "_engine_for", return_value=(None, "")), \
                mock.patch.object(svc, "_handle"), \
                mock.patch.object(audio, "MicCapture", return_value=cap):
            svc.start()
            deadline = time.time() + 3
            while time.time() < deadline and not any("丢" in n for n in notices):
                time.sleep(0.02)
            svc.stop(wait=2)
        self.assertTrue(any("丢" in n for n in notices), notices)


class TestLoopbackLifecycle(unittest.TestCase):
    """stop() 之后泵线程可能还卡在 record() 里：句柄丢了就再也等不到它，
    再 start() 会叠出第二个泵，老泵退出时还会关掉新 recorder。"""

    def _cap_with_slow_pump(self):
        cap = audio.LoopbackCapture()
        started, release = threading.Event(), threading.Event()

        def slow_pump():
            cap._q.put(np.zeros(480, dtype=np.float32))   # 让 start() 立刻确认开了
            started.set()
            release.wait(3)

        return cap, started, release, slow_pump

    def test_stop_keeps_handle_while_pump_still_running(self):
        cap, started, release, slow_pump = self._cap_with_slow_pump()
        with mock.patch.object(cap, "_pump", side_effect=slow_pump):
            cap.start()
            self.assertTrue(started.wait(2))
            cap.stop()
            self.assertIsNotNone(cap._thread)
            self.assertTrue(cap._thread.is_alive())
            release.set()
            cap._thread.join(timeout=2)
            cap.stop()
            self.assertIsNone(cap._thread)

    def test_start_refuses_while_old_pump_alive(self):
        cap, started, release, slow_pump = self._cap_with_slow_pump()
        with mock.patch.object(cap, "_pump", side_effect=slow_pump):
            cap.start()
            self.assertTrue(started.wait(2))
            cap.stop()
            with self.assertRaises(RuntimeError):
                cap.start()
            release.set()
            cap._thread.join(timeout=2)
            cap.stop()


class _FakeEngine:
    def __init__(self, backend="cpu"):
        self.backend = backend
        self.closed = False

    def close(self):
        self.closed = True


class TestVoiceEngines(unittest.TestCase):
    """换模型/退出时旧引擎必须释放：Whisper 一份几百 MB，声纹一份几十 MB。"""

    def test_switching_asr_model_closes_previous_engine(self):
        svc = VoiceService({"voice_asr_model": "whisper-small", "voice_device": "cpu"},
                           lambda: None, lambda: None)
        first, second = _FakeEngine(), _FakeEngine()
        spec = SimpleNamespace(kind="asr", installed=True, name="A", dir=Path("."))
        with mock.patch.object(voice_mod, "by_id", return_value=spec), \
                mock.patch.object(voice_mod, "AsrEngine", side_effect=[first, second]):
            svc._asr_engine()
            svc.cfg["voice_asr_model"] = "whisper-base"
            svc._asr_engine()
        self.assertTrue(first.closed)
        self.assertFalse(second.closed)

    def test_switching_speaker_model_closes_previous_embedder(self):
        svc = VoiceService({"voice_speaker": True, "voice_spk_model": "campplus-zh-en"},
                           lambda: None, lambda: None)
        first, second = _FakeEngine(), _FakeEngine()
        spec = SimpleNamespace(kind="spk", installed=True, dir=Path("."))
        with mock.patch.object(voice_mod, "by_id", return_value=spec), \
                mock.patch.object(voice_mod, "SpeakerEmbedder", side_effect=[first, second]):
            svc._spk_engine()
            svc.cfg["voice_spk_model"] = "campplus-other"
            svc._spk_engine()
        self.assertTrue(first.closed)
        self.assertFalse(second.closed)

    def test_shutdown_closes_asr_and_speaker_engines(self):
        svc = VoiceService({}, lambda: None, lambda: None)
        asr, spk = _FakeEngine(), _FakeEngine()
        svc._asr, svc._spk = asr, spk
        svc.shutdown()
        self.assertTrue(asr.closed)
        self.assertTrue(spk.closed)


class TestVoiceThread(unittest.TestCase):
    def test_stop_keeps_handle_while_thread_still_running(self):
        svc = VoiceService({}, lambda: None, lambda: None)
        started, release = threading.Event(), threading.Event()

        def slow_run():
            started.set()
            release.wait(3)

        with mock.patch.object(svc, "_run", side_effect=slow_run):
            svc.start()
            self.assertTrue(started.wait(2))
            svc.stop(wait=0.05)
            self.assertTrue(svc.running)
            self.assertIsNotNone(svc._thread)
            release.set()
            svc._thread.join(timeout=2)
            svc.stop(wait=0.1)
            self.assertFalse(svc.running)
            self.assertIsNone(svc._thread)


def _bare_llama(post):
    """不起进程的 LlamaServerTranslator：只留批量/重译链路要用的状态。"""
    from app.models.llama_server import LlamaServerTranslator

    eng = object.__new__(LlamaServerTranslator)
    eng.spec = SimpleNamespace(src="en", id="fake-gguf")
    eng.name = "local:fake-gguf"
    eng._lock = threading.RLock()
    eng._proc = None
    eng._log = None
    eng._closed = False
    eng._fails = 0
    eng._bad = set()
    eng.last_ms = 0.0
    eng._post = post
    eng._alive = lambda: True
    eng._reboot = lambda: False
    return eng


class TestLlamaBatchAlignment(unittest.TestCase):
    """流式行数不齐时，错位译文不能上屏、不能进缓存。"""

    def test_aligned_stream_still_fires(self):
        def post(texts, target, fire=None):
            if fire is not None:
                fire(0, "攻击力")
                fire(1, "防御力")
            return "攻击力\n防御力"

        fired: list[tuple[int, str]] = []
        eng = _bare_llama(post)
        out = eng._batch(["Attack power", "Defense power"], "zh",
                         fire=lambda i, v: fired.append((i, v)))

        self.assertEqual(out, ["攻击力", "防御力"])
        self.assertEqual(fired, [(0, "攻击力"), (1, "防御力")])

    def test_misaligned_stream_never_fires(self):
        def post(texts, target, fire=None):
            if fire is not None:
                fire(0, "防御力")
                fire(1, "攻击力")
            return "防御力\n攻击力\n多吐的一行"

        fired: list[tuple[int, str]] = []
        eng = _bare_llama(post)
        out = eng._batch(["Attack power", "Defense power"], "zh",
                         fire=lambda i, v: fired.append((i, v)))

        self.assertEqual(out, [None, None])
        self.assertEqual(fired, [])

    def test_misaligned_stream_does_not_poison_cache(self):
        texts = ["Attack power", "Defense power"]

        def post(ts, target, fire=None):
            if len(ts) > 1:
                # 两行译反了还多吐一行：位置对齐不可信；补译时 server 崩了
                if fire is not None:
                    fire(0, "防御力")
                    fire(1, "攻击力")
                return "防御力\n攻击力\n多吐的一行"
            raise RuntimeError("llama-server 崩了")

        eng = _bare_llama(post)
        with tempfile.TemporaryDirectory() as td:
            cache = TranslationCache(Path(td) / "cache.db")
            try:
                svc = TranslateService(cache, primary=eng,
                                       use_glossary=False, auto_lang=False)
                out = svc.translate(texts, "zh", on_line=lambda i, v: None)

                self.assertIsNone(cache.get(texts[0], "zh", eng.name))
                self.assertIsNone(cache.get(texts[1], "zh", eng.name))
                self.assertNotEqual(out[0], "防御力")
            finally:
                cache.close()


class TestEngineLifecycle(unittest.TestCase):
    """关闭后的引擎不能再把 llama-server 拉起来，否则留下孤儿进程。"""

    def test_translate_after_close_never_reboots(self):
        eng = _bare_llama(lambda texts, target, fire=None: "攻击力")
        reboots: list[int] = []
        eng._alive = lambda: False
        eng._reboot = lambda: reboots.append(1) or True
        eng.close()

        with self.assertRaises(RuntimeError):
            eng.translate(["Attack power"], "zh")
        self.assertEqual(reboots, [])

    def test_translate_reboots_when_process_died(self):
        eng = _bare_llama(lambda texts, target, fire=None: "攻击力")
        reboots: list[int] = []
        eng._alive = lambda: False
        eng._reboot = lambda: reboots.append(1) or True

        self.assertEqual(eng.translate(["Attack power"], "zh"), ["攻击力"])
        self.assertEqual(reboots, [1])

    def test_close_during_boot_kills_the_new_process(self):
        from app.models import llama_server as ls

        with tempfile.TemporaryDirectory() as td:
            eng = _bare_llama(lambda texts, target, fire=None: "")
            eng.spec = SimpleNamespace(dir=Path(td), src="en", id="fake-gguf",
                                       files=[SimpleNamespace(local="m.gguf")])
            eng.threads, eng.ctx = 8, 2048
            eng._await_ready = lambda timeout: None
            eng.warmup = lambda: None
            killed: list[str] = []
            proc = SimpleNamespace(
                poll=lambda: None,
                terminate=lambda: killed.append("terminate"),
                wait=lambda timeout=None: 0,
                kill=lambda: killed.append("kill"))

            def adopt(_p):          # 进程刚起来，关闭就到了
                eng.close()

            with mock.patch.object(ls.subprocess, "Popen", return_value=proc), \
                    mock.patch.object(ls, "_adopt", side_effect=adopt):
                with self.assertRaises(RuntimeError):
                    eng._boot(eng.spec, Path(td), 0, 1.0)

        self.assertIn("terminate", killed)
        self.assertIsNone(eng._proc)


class TestSupervisorShutdown(unittest.TestCase):
    def test_ensure_after_close_does_not_boot(self):
        from app.supervisor import QwenChat

        q = QwenChat()
        q.close()
        with mock.patch("app.supervisor._qwen_dir",
                        side_effect=AssertionError("关闭后不应再找模型")):
            with self.assertRaises(RuntimeError):
                q.ensure()


class TestOverlayArbitration(unittest.TestCase):
    """重叠仲裁必须按全集算：局部重绘不能把被挤掉的译文画回来。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _item(rid, rect, text, rev):
        from app.overlay import OverlayItem
        return OverlayItem(rid=rid, rect=rect, text=text, fg=(0, 0, 0),
                           bg=(255, 255, 255), rev=rev)

    def test_partial_repaint_does_not_paint_dropped_item(self):
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QImage, QPainter
        from app.overlay import paint_items

        a = self._item(1, (0, 0, 100, 20), "A", 1)
        b = self._item(2, (10, 0, 100, 20), "B", 2)     # rev 更新，仲裁保留 B
        img = QImage(300, 60, QImage.Format_ARGB32)
        img.fill(0)
        painter = QPainter(img)
        paint_items(painter, [a, b], QRectF(0, 0, 5, 20))  # 脏区只碰到 A
        painter.end()

        self.assertTrue(
            all(img.pixelColor(x, y).alpha() == 0
                for x in range(0, 5) for y in range(0, 20)),
            "被仲裁掉的条目在局部重绘里又画出来了")

    def test_set_items_marks_item_dropped_by_arbitration_dirty(self):
        from app.overlay import Overlay, cover_of

        ov = Overlay()
        a = self._item(1, (0, 0, 100, 20), "A", 1)
        ov.set_items([a])
        b = self._item(2, (10, 0, 100, 20), "B", 2)     # 压在 A 上，A 会被仲裁掉
        calls: list[tuple] = []
        with mock.patch.object(ov, "update",
                               side_effect=lambda *args: calls.append(args)):
            ov.set_items([a, b])

        full = any(not args for args in calls)
        covers_a = any(args and args[0].contains(cover_of(a.rect)) for args in calls)
        self.assertTrue(full or covers_a, f"A 的区域没进脏区：{calls}")


class TestPeekTrigger(unittest.TestCase):
    """钩子回调里不能抓屏；UIA 文本事件驱动的刷新必须限流。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _ctrl(self):
        from app import peek as pk
        return pk.PeekController(None, lambda: "zh")

    def test_press_defers_grab_out_of_hook_callback(self):
        """整屏抓取约 40ms 起步，低层钩子回调超时会被系统直接摘掉钩子。"""
        ctrl = self._ctrl()
        calls: list = []
        with mock.patch.object(ctrl, "refresh",
                               side_effect=lambda manual=False: calls.append(manual)):
            ctrl._press()
            self.assertEqual(calls, [], "钩子回调里做了整屏抓取")
            self.app.processEvents()
            self.assertEqual(len(calls), 1, "推迟后的抓屏没发生")

    def test_event_refresh_is_throttled(self):
        ctrl = self._ctrl()
        calls: list = []
        with mock.patch.object(ctrl, "refresh",
                               side_effect=lambda manual=False: calls.append(manual)):
            self.assertFalse(ctrl.refresh_if_holding())     # 没按住：不刷
            ctrl._holding = True
            self.assertTrue(ctrl.refresh_if_holding())
            self.assertFalse(ctrl.refresh_if_holding())     # 紧跟的第二条事件：不刷
            self.assertEqual(len(calls), 1)


class TestLabVlmThread(unittest.TestCase):
    """VLM 精读在 worker 线程跑：控件只能由 GUI 线程碰，抓屏失败也要还 DC。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    class _NoTouch:
        def __init__(self, name):
            self._name = name

        def __getattr__(self, item):
            raise AssertionError(f"worker 线程碰了控件 {self._name}.{item}")

    class _FakeCap:
        instances: list = []

        def __init__(self, w, h, fail=False):
            self.closed = False
            self.fail = fail
            _ = (w, h)
            TestLabVlmThread._FakeCap.instances.append(self)

        def grab(self, x, y):
            _ = (x, y)
            if self.fail:
                raise OSError("BitBlt failed")
            return np.zeros((4, 4, 4), dtype=np.uint8)

        def close(self):
            self.closed = True

    class _FakeEngine:
        last_ms = 12.0

        def recognize_bgra(self, frame, mode):
            _ = (frame, mode)
            return "Hello"

    class _FakeService:
        def translate(self, lines, target):
            _ = target
            return [f"{s}译文" for s in lines]

    def _page(self, fail_grab=False):
        from PySide6.QtCore import QRect

        self._FakeCap.instances = []
        page = ui_lab_module.LabPage(
            {}, lambda cfg: None, self._FakeService(), lambda: "zh",
            lambda: self._FakeEngine(), lambda: None, lambda *a: None)
        self.addCleanup(page.deleteLater)
        rect = QRect(10, 20, 100, 40)
        cap_cls = lambda w, h: self._FakeCap(w, h, fail_grab)  # noqa: E731
        return page, rect, cap_cls

    def _run_off_thread(self, page, rect):
        err: list = []

        def target():
            try:
                page._run_vlm(rect, "ocr")
            except BaseException as exc:   # noqa: BLE001
                err.append(exc)

        t = threading.Thread(target=target)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "worker 卡住了")
        self.assertEqual(err, [], f"worker 线程出错：{err}")

    def test_worker_never_touches_widgets(self):
        page, rect, cap_cls = self._page()
        page.log = self._NoTouch("log")
        page.vlm_out = self._NoTouch("vlm_out")
        page.vlm_mode = self._NoTouch("vlm_mode")
        with mock.patch.object(ui_lab_module.win32, "ScreenCapturer", cap_cls), \
                mock.patch.object(ui_lab_module, "dpi_scale", return_value=1.0):
            self._run_off_thread(page, rect)

    def test_result_lands_on_widgets(self):
        page, rect, cap_cls = self._page()
        with mock.patch.object(ui_lab_module.win32, "ScreenCapturer", cap_cls), \
                mock.patch.object(ui_lab_module, "dpi_scale", return_value=1.0):
            self._run_off_thread(page, rect)
            self.app.processEvents()
        self.assertIn("Hello", page.vlm_out.toPlainText())
        self.assertIn("完成", page.log.text())

    def test_capturer_is_closed_when_grab_fails(self):
        page, rect, cap_cls = self._page(fail_grab=True)
        with mock.patch.object(ui_lab_module.win32, "ScreenCapturer", cap_cls), \
                mock.patch.object(ui_lab_module, "dpi_scale", return_value=1.0):
            self._run_off_thread(page, rect)
            self.app.processEvents()
        self.assertTrue(self._FakeCap.instances and self._FakeCap.instances[0].closed,
                        "抓屏失败后没还 DC")
        self.assertIn("失败", page.log.text())

    def test_dpr_follows_the_selection_screen(self):
        """截图的缩放要按选区所在屏取：副屏 150% 时用主屏 100% 换算会截错。"""
        from PySide6.QtCore import QRect, QRectF
        from PySide6.QtGui import QGuiApplication

        page, _, _ = self._page()

        class _Scr:
            def __init__(self, d):
                self._d = d

            def devicePixelRatio(self):
                return self._d

        with mock.patch.object(QGuiApplication, "screenAt", return_value=_Scr(1.5)):
            self.assertEqual(page._dpr_at(QRectF(0, 0, 10, 10)), 1.5)
            self.assertEqual(page._dpr_at(QRect(0, 0, 10, 10)), 1.5)

        with mock.patch.object(QGuiApplication, "screenAt", return_value=None), \
                mock.patch.object(QGuiApplication, "primaryScreen",
                                  return_value=_Scr(1.25)):
            self.assertEqual(page._dpr_at(QRectF(0, 0, 10, 10)), 1.25,
                             "取不到屏时应退回主屏缩放，而不是硬编码 1.0")

    def test_mode_is_read_before_the_thread_starts(self):
        page, rect, _ = self._page()
        page.vlm_mode.setCurrentIndex(1)
        captured: dict = {}

        class _FakeThread:
            def __init__(self, target=None, args=(), daemon=None):
                _ = (target, daemon)
                captured["args"] = args

            def start(self):
                pass

        with mock.patch.object(threading, "Thread", _FakeThread):
            page._on_snip(rect)
        args = captured["args"]
        # 第三项是 GUI 线程算好的屏幕缩放（副屏混合 DPI 时不能再用主屏标量）
        self.assertEqual(args[:2], (rect, "table"))
        self.assertIsInstance(args[2], float)
        self.assertGreater(args[2], 0)


class _FakeVocab:
    def __len__(self):
        return 0

    def all(self):
        return []


class _FakePeek:
    def __init__(self):
        self.calls: list = []
        self.mem = SimpleNamespace(set_vocab=lambda words: None)

    def set_enabled(self, on):
        self.calls.append(("enabled", bool(on)))

    def set_learning(self, on):
        self.calls.append(("learning", bool(on)))


class TestStudyToggle(unittest.TestCase):
    """「屏幕上点词」关掉时膜也要关：否则膜还挂在屏上、钩子还在收键。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from app import ui_study

        cfg = {"learning_enabled": True, "peek_enabled": True}
        saved: list = []
        peek = _FakePeek()
        page = ui_study.StudyPage(None, _FakeVocab(), None, lambda: "zh",
                                  peek, cfg, saved.append)
        self.addCleanup(page.deleteLater)
        return page, cfg, saved, peek

    def test_unchecking_study_disables_membrane(self):
        page, cfg, saved, peek = self._page()
        page._on_click_toggle(False)

        self.assertIn(("enabled", False), peek.calls)
        self.assertIn(("learning", False), peek.calls)
        self.assertFalse(cfg["peek_enabled"])
        self.assertFalse(cfg["learning_enabled"])
        self.assertTrue(saved)


class TestStudyToggleSync(unittest.TestCase):
    """查词页关掉点词后，主面板与托盘的膜勾选必须跟着关，三处不能各说各话。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from app.ui_kit import apply as apply_theme
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app)

    def setUp(self):
        from app import main as main_mod

        self.main_mod = main_mod
        cfg = main_mod.load_config()
        cfg.update({
            "peek_enabled": True, "learning_enabled": True,
            "bridge_enabled": False, "llm_enabled": False,
            "start_in_mini": False, "mini_x": None, "mini_y": None,
            "mini_edge": "", "mini_state": "float", "mini_pin": False,
        })
        self.patches = [
            mock.patch("app.main.load_config", lambda: dict(cfg)),
            mock.patch("app.main.save_config", lambda c: None),
            mock.patch("app.main.warm_ocr", lambda: None),
            mock.patch("app.main.EngineManager.load_async", lambda self, mid: None),
            mock.patch("app.main.TranslateService.warm_multi", lambda self: None),
            mock.patch("app.main.GlobalHotkey.register", lambda self, hid, mods, vk: True),
            mock.patch("app.main.GlobalHotkey.unregister_all", lambda self: None),
            mock.patch("app.main.win32.list_windows", lambda **_: []),
            mock.patch("app.main.win32.get_window_rect", lambda hwnd: None),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])

    def test_unchecking_study_unchecks_membrane_everywhere(self):
        win = self.main_mod.ControlPanel()
        self.addCleanup(win.close)
        # 托盘动作在 start() 里才建，且 offscreen 下默认判定「无托盘」直接跳过
        with mock.patch.object(self.main_mod.QSystemTrayIcon, "isSystemTrayAvailable",
                               staticmethod(lambda: True)):
            win._build_tray()
        calls: list = []
        win.peek.set_enabled = lambda on: calls.append(("enabled", bool(on)))
        win.peek.set_learning = lambda on: calls.append(("learning", bool(on)))

        win.study_page.click_check.setChecked(False)

        self.assertIn(("enabled", False), calls)
        self.assertFalse(win.cfg["peek_enabled"])
        self.assertFalse(win.peek_check.isChecked())
        self.assertFalse(win.tray_peek.isChecked())


class TestScreenCapturerCleanup(unittest.TestCase):
    """构造中途失败必须把已拿到的 DC 还回去，否则 GDI 对象一路泄漏。"""

    def test_failed_construction_releases_dcs(self):
        from app import win32

        with mock.patch.object(win32, "gdi32") as gdi, \
                mock.patch.object(win32, "user32") as usr:
            gdi.CreateCompatibleDC.return_value = 4242
            gdi.CreateDIBSection.return_value = 0        # 创建位图失败
            usr.GetDC.return_value = 1111
            with self.assertRaises(OSError):
                win32.ScreenCapturer(320, 200)
            gdi.DeleteDC.assert_called_once_with(4242)
            usr.ReleaseDC.assert_called_once_with(None, 1111)


class TestTyperTarget(unittest.TestCase):
    """HWND 会被系统回收：把译文打进别人的窗口比不输出严重得多。"""

    def test_deliver_refuses_closed_window(self):
        from app import typer

        with mock.patch.object(typer.user32, "IsWindow", return_value=False), \
                mock.patch.object(typer, "focus") as focus, \
                mock.patch.object(typer, "type_text") as tt:
            ok, msg = typer.deliver("你好", hwnd=1234)
        self.assertFalse(ok)
        self.assertIn("关闭", msg)
        focus.assert_not_called()
        tt.assert_not_called()

    def test_deliver_refuses_recycled_handle(self):
        from app import typer

        with mock.patch.object(typer.user32, "IsWindow", return_value=True), \
                mock.patch.object(typer, "window_pid", return_value=4242), \
                mock.patch.object(typer, "focus") as focus, \
                mock.patch.object(typer, "type_text") as tt:
            ok, msg = typer.deliver("你好", hwnd=1234, expect_pid=777)
        self.assertFalse(ok)
        self.assertIn("回收", msg)
        focus.assert_not_called()
        tt.assert_not_called()

    def test_deliver_types_into_matching_window(self):
        from app import typer

        with mock.patch.object(typer.user32, "IsWindow", return_value=True), \
                mock.patch.object(typer, "window_pid", return_value=777), \
                mock.patch.object(typer, "focus", return_value=True), \
                mock.patch.object(typer, "foreground_pid", return_value=777), \
                mock.patch.object(typer, "type_text", return_value=True) as tt:
            ok, msg = typer.deliver("你好", hwnd=1234, expect_pid=777)
        self.assertTrue(ok, msg)
        tt.assert_called_once()


class _FakeScreen:
    """只提供多屏换算要用的四个接口。"""

    def __init__(self, dpr, geometry=None, virtual=None):
        self._dpr = dpr
        self._geometry = geometry or QRect(0, 0, 1920, 1080)
        self._virtual = virtual or self._geometry

    def devicePixelRatio(self):
        return self._dpr

    def geometry(self):
        return self._geometry

    def virtualGeometry(self):
        return self._virtual

    def availableGeometry(self):
        return self._geometry


class _FakeVirtualCapturer:
    """替身抓屏器：记下尺寸与原点，返回纯黑帧。"""

    instances: list = []

    def __init__(self, w, h):
        self.size = (w, h)
        self.origin = None
        self.closed = False
        _FakeVirtualCapturer.instances.append(self)

    def grab(self, x, y):
        self.origin = (x, y)
        return np.zeros((self.size[1], self.size[0], 4), np.uint8)

    def close(self):
        self.closed = True


class TestLensGate(unittest.TestCase):
    """同模式只许一条在跑：闸门的"查+占"和"放+领"都必须在锁内完成。

    这两个方法不碰窗口，直接拿裸对象测语义即可（否则要起整个 LensPanel）。
    """

    def _gate(self):
        import threading as _t

        from app.lens import LensPanel

        # 走 LensPanel.__new__（QObject 子类不能用 object.__new__）：不建控件，
        # 只把闸门要用的三个字段摆上，专测并发语义
        p = LensPanel.__new__(LensPanel)
        p._inflight = set()
        p._pending = {}
        p._gate_lock = _t.Lock()
        p._quitting = False
        return p

    def test_second_claim_is_parked_as_pending(self):
        p = self._gate()
        self.assertTrue(p._claim(1, "a", "translate"), "第一次该占到")
        self.assertFalse(p._claim(2, "b", "translate"), "第二次不该再起一条")
        self.assertEqual(p._pending["translate"], (2, "b"))
        self.assertEqual(p._inflight, {"translate"})

    def test_release_hands_over_the_pending_one_and_keeps_the_slot(self):
        p = self._gate()
        p._claim(1, "a", "translate")
        p._claim(2, "b", "translate")
        nxt = p._release("translate")
        self.assertEqual(nxt, (2, "b"))
        # 关键：领走的那一刻必须已经把占位补回去，否则 GUI 线程在这两步之间
        # 看到"没在跑"就会自己起第二条
        self.assertEqual(p._inflight, {"translate"})
        self.assertEqual(p._pending, {})

    def test_release_without_pending_clears_the_slot(self):
        p = self._gate()
        p._claim(1, "a", "table")
        self.assertIsNone(p._release("table"))
        self.assertEqual(p._inflight, set())

    def test_modes_are_independent(self):
        p = self._gate()
        self.assertTrue(p._claim(1, "a", "translate"))
        self.assertTrue(p._claim(2, "b", "table"))
        self.assertEqual(p._inflight, {"translate", "table"})

    def test_quitting_drops_pending_instead_of_starting_it(self):
        p = self._gate()
        p._claim(1, "a", "translate")
        p._claim(2, "b", "translate")
        p._quitting = True
        self.assertIsNone(p._release("translate"))
        self.assertEqual(p._pending, {}, "退出时还留着整屏副本")
        self.assertEqual(p._inflight, set())

    def test_contention_never_runs_two_threads_for_one_mode(self):
        """复现老 bug 的交错：worker 收尾 release 的同时 GUI 又来 claim。

        老写法 finally 里先 discard 再 pop，GUI 恰好在这两步之间就能自己起
        一条，紧接着 finally 又起一条。这里用"并发计数"直接盯住它。
        """
        import threading as _t

        p = self._gate()
        guard = _t.Lock()
        state = {"live": 0, "peak": 0}

        def work(job):
            with guard:
                state["live"] += 1
                state["peak"] = max(state["peak"], state["live"])
            time.sleep(0.001)                  # 假装在 OCR/翻译
            with guard:
                state["live"] -= 1
            nxt = p._release("translate")      # 模拟 _work 的 finally
            if nxt is not None:
                work(nxt[0])

        for job in range(1, 31):               # 连续 30 次同模式框选
            if p._claim(job, None, "translate"):
                _t.Thread(target=work, args=(job,), daemon=True).start()
            time.sleep(0.001)

        deadline = time.time() + 5
        while time.time() < deadline and (state["live"] or p._inflight):
            time.sleep(0.02)
        self.assertEqual(state["peak"], 1,
                         "同模式并发起了多条整屏线程（闸门漏了）")
        self.assertEqual(p._inflight, set())


class TestLensMultiMonitor(unittest.TestCase):
    """多显示器：选区换算看选区所在屏幕的缩放，面板按全局坐标摆放。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_selection_maps_with_the_dpr_of_its_screen(self):
        from app import lens

        primary, secondary = _FakeScreen(1.0), _FakeScreen(2.0)
        got = []
        with mock.patch.object(lens.win32.user32, "GetSystemMetrics",
                               side_effect=[0, 0, 1920, 1080]), \
                mock.patch.object(lens.win32, "ScreenCapturer", _FakeVirtualCapturer), \
                mock.patch.object(lens.QGuiApplication, "primaryScreen",
                                  staticmethod(lambda: primary)), \
                mock.patch.object(lens.QGuiApplication, "screenAt",
                                  staticmethod(lambda _pt: secondary)):
            ov = lens.LensOverlay()
            ov.accepted.connect(lambda phys, _logi: got.append(phys))
            ov._sel = QRect(10, 20, 30, 40)
            ov._finish(True)
        self.assertEqual(got, [QRect(20, 40, 60, 80)])

    def test_crop_uses_the_dpr_of_the_selection_screen(self):
        from app import lens

        primary, secondary = _FakeScreen(1.0), _FakeScreen(2.0)
        with mock.patch.object(lens.win32.user32, "GetSystemMetrics",
                               side_effect=[0, 0, 1920, 1080]), \
                mock.patch.object(lens.win32, "ScreenCapturer", _FakeVirtualCapturer), \
                mock.patch.object(lens.QGuiApplication, "primaryScreen",
                                  staticmethod(lambda: primary)), \
                mock.patch.object(lens.QGuiApplication, "screenAt",
                                  staticmethod(lambda _pt: secondary)):
            ov = lens.LensOverlay()
            img = ov.crop(QRect(10, 20, 30, 40))
        self.assertEqual((img.width(), img.height()), (60, 80))

    def test_selection_falls_back_to_the_primary_dpr(self):
        from app import lens

        primary = _FakeScreen(1.0)
        got = []
        with mock.patch.object(lens.win32.user32, "GetSystemMetrics",
                               side_effect=[0, 0, 1920, 1080]), \
                mock.patch.object(lens.win32, "ScreenCapturer", _FakeVirtualCapturer), \
                mock.patch.object(lens.QGuiApplication, "primaryScreen",
                                  staticmethod(lambda: primary)), \
                mock.patch.object(lens.QGuiApplication, "screenAt",
                                  staticmethod(lambda _pt: None)):
            ov = lens.LensOverlay()
            ov.accepted.connect(lambda phys, _logi: got.append(phys))
            ov._sel = QRect(10, 20, 30, 40)
            ov._finish(True)
        self.assertEqual(got, [QRect(10, 20, 30, 40)])

    def test_panel_is_placed_next_to_the_global_selection(self):
        from app import lens
        from PySide6.QtGui import QImage

        panel = lens.LensPanel(None, None, lambda: "zh")
        self.addCleanup(panel.deleteLater)
        seen = []
        panel.show_panel_near = lambda rect: seen.append(rect)
        panel.run_mode = lambda *a, **k: None
        panel.overlay = SimpleNamespace(
            crop=lambda sel: QImage(8, 8, QImage.Format.Format_ARGB32),
            geometry=lambda: QRect(-1920, 0, 3840, 1080))
        panel._on_selected(QRect(-1900, 20, 60, 80), QRect(10, 20, 30, 40))
        self.assertEqual(seen, [QRect(-1910, 20, 30, 40)])

    def test_own_window_rects_use_each_window_screen_dpr(self):
        from app import lens
        from PySide6.QtWidgets import QWidget

        panel = lens.LensPanel(None, None, lambda: "zh")
        self.addCleanup(panel.deleteLater)
        w = QWidget()
        w.setGeometry(100, 100, 50, 50)
        w.show()
        self.addCleanup(w.deleteLater)
        g = w.frameGeometry()
        with mock.patch.object(lens.QApplication, "topLevelWidgets",
                               staticmethod(lambda: [w])), \
                mock.patch.object(lens.win32.user32, "GetSystemMetrics",
                                  side_effect=[0, 0, 1920, 1080]), \
                mock.patch.object(w, "screen", lambda: _FakeScreen(2.0)):
            rects = panel._own_window_rects()
        self.assertEqual(rects, [(g.x() * 2, g.y() * 2,
                                  (g.x() + g.width()) * 2,
                                  (g.y() + g.height()) * 2)])


class TestPeekVirtualDesktop(unittest.TestCase):
    """膜要盖住整个虚拟桌面：只抓主屏的话副屏上永远没有译文。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_grab_covers_the_whole_virtual_desktop(self):
        from app import peek

        _FakeVirtualCapturer.instances = []
        with mock.patch.object(peek.win32.user32, "GetSystemMetrics",
                               side_effect=[-1920, 0, 3840, 1080]), \
                mock.patch.object(peek.win32, "ScreenCapturer", _FakeVirtualCapturer):
            frame, _dpr = peek.grab_screen()
        self.assertEqual(len(_FakeVirtualCapturer.instances), 1,
                         "抓屏必须覆盖整个虚拟桌面")
        cap = _FakeVirtualCapturer.instances[0]
        self.assertEqual(cap.size, (3840, 1080))
        self.assertEqual(cap.origin, (-1920, 0))
        self.assertTrue(cap.closed)
        self.assertEqual(frame.shape, (1080, 3840, 4))

    def test_membrane_spans_the_whole_virtual_desktop(self):
        from app import peek

        fake = _FakeScreen(1.0, QRect(0, 0, 1920, 1080),
                           QRect(-1920, 0, 3840, 1080))
        with mock.patch.object(peek.QGuiApplication, "primaryScreen",
                               staticmethod(lambda: fake)):
            mem = peek.Membrane()
        self.addCleanup(mem.deleteLater)
        self.assertEqual(mem.geometry(), QRect(-1920, 0, 3840, 1080))

    def test_refresh_stores_foreground_box_relative_to_the_frame(self):
        from app import peek

        ctrl = peek.PeekController(None, lambda: "zh")
        self.addCleanup(ctrl.mem.deleteLater)
        grabbed = []

        def fake_grab():
            grabbed.append(1)
            return np.zeros((8, 8, 4), np.uint8), 1.0

        with mock.patch.object(peek, "grab_screen", fake_grab), \
                mock.patch.object(peek, "foreground_rect",
                                  lambda: (100, 200, 300, 400)), \
                mock.patch.object(peek.win32.user32, "GetSystemMetrics",
                                  side_effect=[-1920, 0, 3840, 1080]), \
                mock.patch.object(ctrl, "_ensure_worker", lambda: None):
            ctrl.refresh()
            self.assertEqual(grabbed, [], "refresh 不应在调用线程里整屏抓取")
            self.assertTrue(ctrl._pending_refresh)
            job = ctrl._grab_job()
        self.assertEqual(job[2], (2020, 200, 300, 400))

    def test_word_click_reports_global_coordinates(self):
        from app import peek
        from PySide6.QtCore import QRectF

        ctrl = peek.PeekController(None, lambda: "zh")
        self.addCleanup(ctrl.mem.deleteLater)
        ctrl.mem.setGeometry(QRect(-1920, 0, 3840, 1080))
        seen = []
        ctrl.set_word_handler(lambda word, rect, src, tr: seen.append(rect))
        ctrl.mem.word_clicked.emit("hello", QRectF(10, 20, 30, 40), "src", "译文")
        self.assertEqual(seen, [QRectF(-1910, 20, 30, 40)])


class TestWordPopupMultiMonitor(unittest.TestCase):
    """词卡要落在词所在的屏幕上：夹回主屏就等于弹到看不见的地方。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_popup_lands_on_the_screen_under_the_word(self):
        from app import ui_study

        pop = ui_study.WordPopup()
        self.addCleanup(pop.deleteLater)
        secondary = _FakeScreen(1.0, QRect(1920, 0, 1920, 1080))
        with mock.patch.object(ui_study.QGuiApplication, "screenAt",
                               staticmethod(lambda _pt: secondary)):
            pop._place(QRectF(2000, 100, 60, 20))
        self.assertGreaterEqual(pop.x(), 1920)


class TestSubtitleMultiMonitor(unittest.TestCase):
    """字幕条跟着鼠标所在的屏幕走，不然在副屏看视频时字幕在主屏。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_bar_follows_the_cursor_screen(self):
        from app import subtitle

        bar = subtitle.SubtitleBar()
        self.addCleanup(bar.deleteLater)
        secondary = _FakeScreen(1.0, QRect(1920, 0, 1920, 1080))
        with mock.patch.object(subtitle.QGuiApplication, "screenAt",
                               staticmethod(lambda _pt: secondary)):
            bar._relayout()
        self.assertGreaterEqual(bar.x(), 1920)


class TestSnipOverlayMultiMonitor(unittest.TestCase):
    """实验页的框选层同样要盖住虚拟桌面，并回报全局坐标。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _overlay(self):
        from app import ui_lab

        primary = _FakeScreen(1.0, QRect(0, 0, 1920, 1080),
                              QRect(-1920, 0, 3840, 1080))
        with mock.patch.object(ui_lab.QGuiApplication, "primaryScreen",
                               staticmethod(lambda: primary)):
            ov = ui_lab.SnipOverlay()
        self.addCleanup(ov.deleteLater)
        return ov

    def test_overlay_covers_the_virtual_desktop(self):
        self.assertEqual(self._overlay().geometry(), QRect(-1920, 0, 3840, 1080))

    def test_picked_rect_is_global(self):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        ov = self._overlay()
        got = []
        ov.picked.connect(got.append)
        ov._rect = QRect(10, 20, 30, 40)
        ov.mouseReleaseEvent(QMouseEvent(
            QEvent.Type.MouseButtonRelease, QPointF(40, 60), QPointF(40, 60),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier))
        self.assertEqual(got, [QRect(-1910, 20, 30, 40)])


class TestRubyContrast(unittest.TestCase):
    """行间注按底色亮度选字色：bg 是 BGR，权重写反就会在蓝/红底上撞色。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _painted(self, bg_bgr):
        from app import overlay, peek
        from PySide6.QtGui import QImage, QPainter

        img = QImage(400, 200, QImage.Format.Format_ARGB32)
        img.fill(0xFF000000)
        item = overlay.OverlayItem(rid=0, rect=(10.0, 90.0, 220.0, 24.0),
                                   text="译文", fg=(0, 0, 0), bg=bg_bgr, rev=1,
                                   src_px=18.0)
        mem = peek.Membrane()
        self.addCleanup(mem.deleteLater)
        mem.regions = [peek.PeekRegion(item=item, words=[], src="hello")]
        p = QPainter(img)
        mem._paint_ruby(p)
        p.end()
        return {img.pixel(x, y)
                for x in range(img.width()) for y in range(40, 110)}

    def test_light_text_on_azure_background(self):
        # BGR (255,180,0) 是天蓝：亮度约 135，必须用浅色字而不是深色字
        painted = self._painted((255, 180, 0))
        self.assertIn(0xFFF0F2F6, painted)
        self.assertNotIn(0xFF1C1E22, painted)


class _FakeHoverReader:
    """替身 UIA 读取器：记下调用线程，可按需阻塞。"""

    def __init__(self, gate=None):
        self.gate = gate
        self.calls = 0
        self.threads: list = []

    def read_at(self, x, y):
        from app.uia_text import TextSnapshot

        self.calls += 1
        self.threads.append(threading.current_thread())
        if self.gate is not None:
            self.gate.wait(0.5)
        # 文本随位置变化：否则悬停的"同一段文字不重复读"会把它挡掉
        return TextSnapshot(text=f"hello world {x} {y}", app="记事本", ms=12.0,
                            detail="paragraph", point=(x, y))

    def warm(self):
        """生产代码在读取线程里先 warm()（app/hover.py:433）。

        这是替身必须跟上的契约：以前没有它，AttributeError 会让读取线程
        在 warm() 那一步就死掉，三个 TestHoverThreading 用例全红，真正的
        线程回归反而被淹没。
        """


class _FakeHoverService:
    """替身翻译服务：可选地禁止工作线程读 primary（跨线程读写的来源）。"""

    def __init__(self, gate=None, forbid_primary=False):
        self.gate = gate
        self.forbid_primary = forbid_primary
        self.calls: list = []
        self.last_engine = "local:test"
        self.last_ms = 12.0

    @property
    def primary(self):
        if (self.forbid_primary and
                threading.current_thread() is not threading.main_thread()):
            raise AssertionError("工作线程不该读 svc.primary")
        return None

    def translate(self, texts, target):
        self.calls.append((list(texts), target))
        if self.gate is not None:
            self.gate.wait(0.5)
        return ["译文"]


class _FakeHoverMgr:
    busy = False


class TestHoverThreading(unittest.TestCase):
    """悬停取词：UIA 不在界面线程读、线程不无限堆积、关闭时定时器停转。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _hover(self, reader=None, service=None):
        from app import hover as hv

        h = hv.Hover(service or _FakeHoverService(), _FakeHoverMgr(),
                     lambda: "zh")
        h.reader = reader or _FakeHoverReader()
        self.addCleanup(h.shutdown)
        return h

    def _pump(self, pred, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            self.app.processEvents()
            if pred():
                return True
            time.sleep(0.01)
        return False

    def test_timer_only_runs_while_enabled(self):
        from app import hover as hv

        h = self._hover()
        with mock.patch.object(hv, "point_pid", return_value=4242):
            self.assertFalse(h.timer.isActive())
            h.set_enabled(True)
            self.assertTrue(h.timer.isActive())
            h.set_enabled(False)
            self.assertFalse(h.timer.isActive())

    def test_uia_read_happens_off_the_gui_thread(self):
        from app import hover as hv

        reader = _FakeHoverReader()
        h = self._hover(reader)
        with mock.patch.object(hv, "point_pid", return_value=4242):
            h.set_enabled(True)
            h._inspect(300, 400)
            self.assertTrue(self._pump(lambda: reader.threads), "UIA 没被读到")
        self.assertNotIn(threading.main_thread(), reader.threads)

    def test_reads_do_not_stack_up(self):
        from app import hover as hv

        gate = threading.Event()
        self.addCleanup(gate.set)
        reader = _FakeHoverReader(gate)
        h = self._hover(reader)
        with mock.patch.object(hv, "point_pid", return_value=4242):
            h.set_enabled(True)
            for i in range(5):
                h._inspect(100 + i, 200)
            self._pump(lambda: reader.calls >= 1)
        self.assertEqual(reader.calls, 1)

    def test_translations_do_not_stack_up(self):
        from app import hover as hv

        gate = threading.Event()
        self.addCleanup(gate.set)
        svc = _FakeHoverService(gate)
        h = self._hover(_FakeHoverReader(), svc)
        with mock.patch.object(hv, "point_pid", return_value=4242):
            h.set_enabled(True)
            for i in range(4):
                h._inspect(100 + i, 200)
            self._pump(lambda: svc.calls)
        workers = [t for t in threading.enumerate() if t.name == "hover-mt"]
        self.assertEqual(len(workers), 1)

    def test_translation_worker_does_not_read_service_primary(self):
        from app import hover as hv

        svc = _FakeHoverService(forbid_primary=True)
        h = self._hover(_FakeHoverReader(), svc)
        got = []
        h.translation_ready.connect(lambda *a: got.append(a))
        with mock.patch.object(hv, "point_pid", return_value=4242):
            h.set_enabled(True)
            h._inspect(300, 400)
            self.assertTrue(
                self._pump(lambda: got),
                "译文没回到界面线程（工作线程读了 svc.primary？）")


class TestNotice(unittest.TestCase):
    """Notice.text() 是读取标题的方法，不能被同名实例属性遮蔽。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_text_returns_title(self):
        from app.ui_kit import Notice

        n = Notice("还没有模型", "到模型页下载")
        self.assertEqual(n.text(), "还没有模型")


if __name__ == "__main__":
    unittest.main(verbosity=2)
