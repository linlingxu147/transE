"""语音链路多语种 + 流式字幕的回归测试。

覆盖：
  * 语向表：中/英/日/俄 12 个方向 + auto，自动目标语规则；
  * Segmenter.peek()：起句时给流式识别补喂预卷/缓冲；
  * StreamingAsrEngine：sherpa-onnx OnlineRecognizer 的封装（mock 掉 sherpa_onnx）；
  * VoiceService._stream_tick / _stream_finish：partial 预览 → 收句定稿 → 翻译 → result；
  * SubtitleBar.set_partial：灰字预览态、定稿后恢复。
全部不依赖真实模型 / 麦克风 / 网络（offscreen）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt  # noqa: E402

from app import audio  # noqa: E402
from app import voice as voice_mod  # noqa: E402
from app.voice import DIRECTIONS, VoiceService, auto_target, pair_label  # noqa: E402


class TestDirections(unittest.TestCase):
    def test_core_languages_pairwise(self):
        pairs = [v for k, v in DIRECTIONS.items() if k != "auto"]
        self.assertEqual(len(pairs), 12)          # 4 × 3
        for a in ("zh", "en", "ja", "ru"):
            for b in ("zh", "en", "ja", "ru"):
                if a != b:
                    self.assertIn((a, b), pairs)
        self.assertEqual(DIRECTIONS["zh2ja"], ("zh", "ja"))
        self.assertEqual(DIRECTIONS["ru2en"], ("ru", "en"))
        self.assertEqual(DIRECTIONS["auto"], ("", ""))

    def test_labels_and_auto_target(self):
        self.assertEqual(pair_label("ja", "zh"), "日语→中文")
        self.assertEqual(pair_label("ru", "en"), "俄语→英文")
        self.assertEqual(auto_target("zh"), "en")
        self.assertEqual(auto_target("ja"), "zh")
        self.assertEqual(auto_target("ru"), "zh")
        self.assertEqual(auto_target("en"), "zh")


class TestSegmenterPeek(unittest.TestCase):
    def test_peek_tracks_buffer_and_release_clears(self):
        seg = audio.Segmenter(min_speech=0.03)
        self.assertIsNone(seg.peek())
        f1 = np.full(audio.FRAME, 0.05, dtype=np.float32)
        f2 = np.full(audio.FRAME, 0.06, dtype=np.float32)
        self.assertIsNone(seg.push(f1, hold=True))
        self.assertTrue(seg.speaking)
        self.assertEqual(len(seg.peek()), audio.FRAME)
        self.assertIsNone(seg.push(f2, hold=True))
        self.assertEqual(len(seg.peek()), audio.FRAME * 2)
        utt = seg.release()
        self.assertIsNotNone(utt)
        self.assertEqual(len(utt), audio.FRAME * 2)
        self.assertIsNone(seg.peek())


# ---------------- sherpa-onnx 假模块 ----------------
class _FakeStream:
    def __init__(self, rec):
        self.rec = rec
        self.options = {}
        self.finished = False
        self.samples = 0

    def has_option(self, key):
        # 2.0.4 的真实行为：has_option("language") 是 False，但 set_option 有效。
        # 回归用例专门压这一点，防止有人再把 has_option 加回来当门卫。
        return False

    def set_option(self, key, value):
        self.options[key] = value

    def accept_waveform(self, rate, samples):
        self.rec.accept_calls += 1
        self.rec.rate = rate
        self.samples += len(samples)

    def input_finished(self):
        self.finished = True
        self.rec.finished_calls += 1


class _FakeRecognizer:
    instances = []

    def __init__(self):
        self.text = ""
        self.accept_calls = 0
        self.decode_calls = 0
        self.finished_calls = 0
        self.rate = 0
        self.streams = []

    @classmethod
    def from_transducer(cls, **kwargs):
        rec = cls()
        rec.kwargs = kwargs
        cls.instances.append(rec)
        return rec

    def create_stream(self):
        s = _FakeStream(self)
        self.streams.append(s)
        return s

    def is_ready(self, s):
        return self.accept_calls > self.decode_calls

    def decode_stream(self, s):
        self.decode_calls += 1

    def get_result(self, s):
        return self.text


class TestStreamingAsrEngine(unittest.TestCase):
    def _spec(self, d):
        return SimpleNamespace(name="Nemotron 测试", installed=True, dir=Path(d), id="x")

    def test_load_stream_language_and_transcribe(self):
        from app import asr_stream

        fake_mod = SimpleNamespace(OnlineRecognizer=_FakeRecognizer)
        with tempfile.TemporaryDirectory() as td:
            for n in asr_stream.StreamingAsrEngine.files:
                (Path(td) / n).write_bytes(b"x")
            with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_mod}):
                eng = asr_stream.StreamingAsrEngine(self._spec(td), warmup=False)
                rec = eng._rec
                self.assertEqual(rec.kwargs["provider"], "cpu")
                self.assertFalse(rec.kwargs["enable_endpoint_detection"])
                self.assertTrue(rec.kwargs["encoder"].endswith("encoder.int8.onnx"))

                s = eng.create_stream("ja")
                self.assertEqual(s.options.get("language"), "ja")
                s2 = eng.create_stream(None)
                self.assertEqual(s2.options.get("language"), "auto")
                self.assertEqual(eng.backend, "cpu")

                rec.text = "こんにちは 世界"
                out = eng.feed(s, np.zeros(audio.FRAME, dtype=np.float32))
                self.assertEqual(out, "こんにちは世界")     # tidy 去掉 CJK 间空格
                self.assertTrue(rec.decode_calls >= 1)

                rec.text = "こんにちは世界"
                fin = eng.finish(s)
                self.assertTrue(s.finished)
                self.assertEqual(fin, "こんにちは世界")

                rec.text = "hello world"
                res = eng.transcribe(np.zeros(audio.FRAME * 10, dtype=np.float32),
                                     language="en")
                self.assertEqual(res["text"], "hello world")
                self.assertEqual(res["lang"], "en")
                self.assertIn("ms", res)


class _FakeStreamAsr:
    """不依赖 sherpa 的流式引擎替身：只记录喂了多少采样，返回固定文本。"""
    supports_streaming = True

    def __init__(self):
        self.langs = []
        self.streams = []
        self.fed = 0
        self.finished = 0
        self.text = "你好世界"

    def create_stream(self, language=None):
        self.langs.append(language)
        s = object()
        self.streams.append(s)
        return s

    def feed(self, stream, samples):
        self.fed += len(samples)
        return self.text

    def result(self, stream):
        return self.text

    def finish(self, stream):
        self.finished += 1
        return self.text


class TestVoiceStreamingFlow(unittest.TestCase):
    def _mk(self, direction="zh2ja"):
        svc = VoiceService({"voice_direction": direction,
                            "voice_only_focus": False, "voice_focus": -1},
                           lambda: None, lambda: None)
        partials, results = [], []
        svc.partial.connect(lambda t, sp: partials.append((t, sp)), Qt.DirectConnection)
        svc.result.connect(lambda a, b, c, d: results.append((a, b, c, d)),
                           Qt.DirectConnection)
        svc._translate = mock.Mock(return_value=("こんにちは", "fake"))
        return svc, partials, results

    def test_partial_preview_then_final_translation(self):
        svc, partials, results = self._mk("zh2ja")
        asr = _FakeStreamAsr()
        seg = audio.Segmenter()
        item = {"name": "mic", "seg": seg, "stream": None, "fed": 0,
                "partial": "", "partial_at": 0.0, "t0": 0.0}
        frames = [np.full(audio.FRAME, 0.05, dtype=np.float32) for _ in range(10)]  # 0.3s

        # 第 1 帧：起句 → 建流（锁定源语 zh）、把预卷/缓冲一次喂进去 → 发首条预览
        utt = seg.push(frames[0], hold=True)
        self.assertIsNone(utt)
        svc._stream_tick(item, frames[0], utt, False, asr)
        self.assertIsNotNone(item["stream"])
        self.assertEqual(asr.langs, ["zh"])
        self.assertEqual(asr.fed, audio.FRAME)
        self.assertEqual(partials, [("你好世界", "我")])

        # 第 2 帧：同步喂；把节流窗口拨到已过期，验证文本变了才发新预览
        asr.text = "你好世界啊"
        item["partial_at"] = 0.0
        utt = seg.push(frames[1], hold=True)
        svc._stream_tick(item, frames[1], utt, True, asr)
        self.assertEqual(asr.fed, audio.FRAME * 2)
        self.assertEqual(partials[-1], ("你好世界啊", "我"))

        # 第 3 帧：文本没变 → 即便节流到期也不重复发
        n_part = len(partials)
        item["partial_at"] = 0.0
        utt = seg.push(frames[2], hold=True)
        svc._stream_tick(item, frames[2], utt, True, asr)
        self.assertEqual(len(partials), n_part)

        for f in frames[3:]:
            utt = seg.push(f, hold=True)
            svc._stream_tick(item, f, utt, True, asr)

        # 收句：补喂尾巴 → finish → 翻译（zh→ja）→ result
        utt = seg.release()
        svc._stream_tick(item, frames[-1], utt, True, asr)
        self.assertEqual(asr.finished, 1)
        self.assertIsNone(item["stream"])
        self.assertEqual(asr.fed, len(utt))
        svc._translate.assert_called_once_with("你好世界啊", "zh", "ja")
        self.assertEqual(len(results), 1)
        src, tgt, info, speaker = results[0]
        self.assertEqual((src, tgt, speaker), ("你好世界啊", "こんにちは", "我"))
        self.assertIn("识别 流式", info)

    def test_auto_direction_detects_and_targets_chinese(self):
        svc, partials, results = self._mk("auto")
        asr = _FakeStreamAsr()
        asr.text = "こんにちは世界"
        seg = audio.Segmenter()
        item = {"name": "mic", "seg": seg, "stream": None, "fed": 0,
                "partial": "", "partial_at": 0.0, "t0": 0.0}
        frames = [np.full(audio.FRAME, 0.05, dtype=np.float32) for _ in range(10)]
        utt = seg.push(frames[0], hold=True)
        svc._stream_tick(item, frames[0], utt, False, asr)
        self.assertEqual(asr.langs, [""])          # auto → 流语言为空（自动判）
        for f in frames[1:]:
            utt = seg.push(f, hold=True)
            svc._stream_tick(item, f, utt, True, asr)
        utt = seg.release()
        svc._stream_tick(item, frames[-1], utt, True, asr)
        svc._translate.assert_called_once_with("こんにちは世界", "ja", "zh")
        self.assertEqual(results[0][1], "こんにちは")

    def test_partial_suppressed_for_locked_loop(self):
        svc, partials, _ = self._mk("en2zh")
        svc.cfg["voice_only_focus"] = True
        svc.cfg["voice_focus"] = 0
        svc._emit_partial("hello", "loop")
        self.assertEqual(partials, [])
        svc.cfg["voice_only_focus"] = False
        svc._emit_partial("hello", "loop")
        self.assertEqual(partials, [("hello", "对方")])


class TestSubtitlePartial(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_partial_then_final(self):
        from app.subtitle import SubtitleBar

        bar = SubtitleBar()
        self.addCleanup(bar.deleteLater)
        bar.set_partial("你好世界", "我  ·  识别中…")
        self.assertTrue(bar._partial)
        self.assertEqual(bar._src, "你好世界")
        self.assertEqual(bar._tgt, "")
        bar.set_text("你好世界", "Hello world", "我  ·  识别 流式")
        self.assertFalse(bar._partial)
        self.assertEqual(bar._tgt, "Hello world")
        bar.set_partial("再来一句")
        self.assertTrue(bar._partial)
        bar.clear_partial()
        self.assertFalse(bar._partial)
        self.assertEqual(bar._src, "")


class _FakeOfflineStream:
    def __init__(self, rec):
        self.rec = rec
        self.result = None

    def accept_waveform(self, rate, samples):
        self.rec.rate = rate
        self.rec.samples = len(samples)


class _FakeOfflineRecognizer:
    """模拟 sherpa_onnx.OfflineRecognizer（from_qwen3_asr）。"""

    instances = []

    def __init__(self):
        self.kwargs = {}
        self.text = ""
        self.rate = 0
        self.samples = 0
        self.decodes = 0
        self.streams = []

    @classmethod
    def from_qwen3_asr(cls, **kwargs):
        rec = cls()
        rec.kwargs = kwargs
        cls.instances.append(rec)
        return rec

    def create_stream(self):
        s = _FakeOfflineStream(self)
        self.streams.append(s)
        return s

    def decode_stream(self, s):
        self.decodes += 1
        s.result = SimpleNamespace(text=self.text)


class TestQwen3AsrEngine(unittest.TestCase):
    def _spec(self, d):
        return SimpleNamespace(name="Qwen3-ASR 测试", installed=True,
                               dir=Path(d), id="qwen3-asr-0.6b")

    def test_load_and_transcribe(self):
        from app import asr_qwen3

        fake_mod = SimpleNamespace(OfflineRecognizer=_FakeOfflineRecognizer)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n in asr_qwen3.Qwen3AsrEngine.files:
                p = root / n
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x")
            with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_mod}):
                eng = asr_qwen3.Qwen3AsrEngine(self._spec(td), warmup=False)
                rec = eng._rec
                self.assertEqual(rec.kwargs["provider"], "cpu")
                self.assertTrue(rec.kwargs["conv_frontend"].endswith("conv_frontend.onnx"))
                self.assertTrue(rec.kwargs["encoder"].endswith("encoder.int8.onnx"))
                self.assertTrue(rec.kwargs["tokenizer"].endswith("tokenizer"))
                self.assertEqual(rec.kwargs["decoding_method"], "greedy_search")
                self.assertEqual(eng.backend, "cpu")
                self.assertFalse(eng.supports_streaming)

                rec.text = "こんにちは 世界"
                res = eng.transcribe(np.zeros(audio.FRAME * 10, dtype=np.float32),
                                     language="ja")
                self.assertEqual(res["text"], "こんにちは世界")
                self.assertEqual(res["lang"], "ja")
                self.assertGreater(rec.samples, 0)
                self.assertEqual(rec.rate, audio.SAMPLE_RATE)
                self.assertIn("ms", res)

                # 不指定语种：由文本检测补一个
                rec.text = "Привет, как дела?"
                res2 = eng.transcribe(np.zeros(audio.FRAME * 10, dtype=np.float32))
                self.assertEqual(res2["lang"], "ru")

    def test_missing_tokenizer_file_is_reported(self):
        from app import asr_qwen3

        fake_mod = SimpleNamespace(OfflineRecognizer=_FakeOfflineRecognizer)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n in asr_qwen3.Qwen3AsrEngine.files[:-1]:
                p = root / n
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x")
            with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_mod}):
                with self.assertRaises(FileNotFoundError):
                    asr_qwen3.Qwen3AsrEngine(self._spec(td), warmup=False)


class TestRegistryEntry(unittest.TestCase):
    def test_qwen3_asr_entry(self):
        from app.models.registry import asr_specs, by_id

        spec = by_id("qwen3-asr-0.6b")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.kind, "asr")
        self.assertEqual(spec.runtime, "sherpa_qwen3")
        self.assertIn(spec, asr_specs())
        locals_ = [f.local for f in spec.files]
        for need in ("conv_frontend.onnx", "encoder.int8.onnx",
                     "decoder.int8.onnx", "tokenizer/vocab.json",
                     "tokenizer/merges.txt", "tokenizer/tokenizer_config.json"):
            self.assertIn(need, locals_)
        self.assertGreater(spec.total_size, 900_000_000)

    def test_nemotron_streaming_entry(self):
        from app.models.registry import asr_specs, by_id

        spec = by_id("nemotron-3.5-streaming-0.6b")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.kind, "asr")
        self.assertEqual(spec.runtime, "sherpa_stream")
        self.assertEqual([f.local for f in spec.files],
                         ["encoder.int8.onnx", "decoder.int8.onnx",
                          "joiner.int8.onnx", "tokens.txt"])
        self.assertIn(spec, asr_specs())

    def test_voice_engine_dispatch_uses_streaming_engine(self):
        svc = VoiceService({"voice_asr_model": "nemotron-3.5-streaming-0.6b",
                            "voice_device": "cpu"}, lambda: None, lambda: None)
        spec = SimpleNamespace(kind="asr", installed=True, name="N",
                               dir=Path("."), runtime="sherpa_stream")
        eng = SimpleNamespace(backend="cpu", close=lambda: None)
        with mock.patch.object(voice_mod, "by_id", return_value=spec), \
                mock.patch.object(voice_mod, "StreamingAsrEngine",
                                  return_value=eng) as mk, \
                mock.patch.object(voice_mod, "AsrEngine") as whisper:
            self.assertIs(svc._asr_engine(), eng)
        mk.assert_called_once()
        whisper.assert_not_called()

    def test_voice_engine_dispatch_uses_qwen3_engine(self):
        svc = VoiceService({"voice_asr_model": "qwen3-asr-0.6b",
                            "voice_device": "cuda"}, lambda: None, lambda: None)
        spec = SimpleNamespace(kind="asr", installed=True, name="Q",
                               dir=Path("."), runtime="sherpa_qwen3")
        eng = SimpleNamespace(backend="cpu", close=lambda: None)
        with mock.patch.object(voice_mod, "by_id", return_value=spec), \
                mock.patch.object(voice_mod, "Qwen3AsrEngine",
                                  return_value=eng) as mk, \
                mock.patch.object(voice_mod, "AsrEngine") as whisper, \
                mock.patch.object(voice_mod, "StreamingAsrEngine") as stream:
            self.assertIs(svc._asr_engine(), eng)
        mk.assert_called_once()
        whisper.assert_not_called()
        stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()