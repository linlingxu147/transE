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
                p._ocr_q.put_nowait(_FrameJob([], np.zeros((2, 2, 4), np.uint8), 0, 0))
                p._tx_q.put_nowait(_TextJob(1, 1, "old"))
                p.start(None, 1.0)
                self.assertEqual(p._epoch, 1)
                self.assertTrue(p._ocr_q.empty())
                self.assertTrue(p._tx_q.empty())
                p.stop()
            cache.close()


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
