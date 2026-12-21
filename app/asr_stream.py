"""流式语音识别：sherpa-onnx 在线识别器（Nemotron 3.5 ASR Streaming 0.6B）。

Nemotron 3.5 是 cache-aware FastConformer-RNNT：音频按块喂进去，块到就出字，
不用等整句说完。ONNX int8 权重约 680MB，560ms 块在 CPU 上就能实时
（官方实测 RTF≈0.16），所以显卡留给 Hy-MT3 翻译，不和翻译抢显存。

与 AsrEngine（整句 Whisper）的区别：
- 整句接口是「一段音频 → 一段文本」；
- 流式接口是「create_stream → 按帧 feed → 随时 result 取当前预览 → finish 定稿」。
  断句交给 VoiceService 的 Segmenter（能量 VAD / PTT / 最长时长），本引擎不管。
- 语种按流设置：stream.set_option("language", "zh"/"ja"/"ru"/"en"/"auto")。
  传空串（None）即 auto，模型自动检测并去掉语言标签。

两个坑：
1. 模型的 40 个 locale 里，英/日/俄/韩等 19 个是「转写就绪」档，中文（zh-CN）
   和另外 12 个属于「宽覆盖」档——能用，错字率略高；中文不达标时换
   Qwen3-ASR（同尺寸，中英日俄+方言）或在固定方向时直接用中文 locale。
2. 本引擎固定走 CPU（ONNX Runtime CPU EP）。device 参数只为和 AsrEngine
   保持同一签名，不生效；int8 流式在 CPU 上已经跟得上实时，没必要抢显卡。
"""
from __future__ import annotations

import os
import threading
import time

import numpy as np

from .asr import tidy
from .audio import SAMPLE_RATE
from .langdetect import detect
from .models.registry import ModelSpec


def _clean(text: str) -> str:
    """整理识别文本。流式接口拿不到独立的语种字段，用 detect 判一次：
    CJK/假名之间的 token 空格要去掉，英俄文原样保留。"""
    t = text or ""
    return tidy(t, detect(t))


class StreamingAsrEngine:
    """Nemotron 3.5 ASR streaming（sherpa-onnx OnlineRecognizer）封装。"""

    supports_streaming = True
    files = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")

    def __init__(self, spec: ModelSpec, device: str = "cpu", threads: int = 0,
                 warmup: bool = True):
        import sherpa_onnx

        if not spec.installed:
            raise FileNotFoundError(f"{spec.name} 尚未下载")
        d = spec.dir
        missing = [n for n in self.files if not (d / n).is_file()]
        if missing:
            raise FileNotFoundError(f"{spec.name} 缺少文件：{', '.join(missing)}")

        self.spec = spec
        self.backend = "cpu"          # 固定 CPU：见模块头注释
        self.last_ms = 0.0
        self.last_lang = ""
        self.last_prob = 0.0
        self._lock = threading.Lock()
        threads = threads or min(4, max(2, (os.cpu_count() or 4)))

        try:
            self._rec = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=str(d / "tokens.txt"),
                encoder=str(d / "encoder.int8.onnx"),
                decoder=str(d / "decoder.int8.onnx"),
                joiner=str(d / "joiner.int8.onnx"),
                num_threads=threads,
                sample_rate=SAMPLE_RATE,
                feature_dim=80,
                # 分块/端点都由 Segmenter 管，这里只做转写
                enable_endpoint_detection=False,
                decoding_method="greedy_search",
                provider="cpu",
            )
        except Exception as exc:
            self._rec = None
            raise RuntimeError(
                f"{spec.name} 加载失败：{type(exc).__name__}: {exc}") from exc
        if warmup:
            self.warmup()

    # ---------------- 流式接口 ----------------
    def create_stream(self, language: str | None = None):
        """新建一条流。language：zh/en/ja/ru…；None 或 "" 让模型自动判。

        注意：sherpa-onnx 2.0.4 里 OnlineStream.has_option("language") 返回
        False，但 set_option("language", ...) 实际是生效的（实测 ja.wav 固定
        ja 后句首乱字消失）。所以这里不能拿 has_option 当门卫，直接 try。
        """
        s = self._rec.create_stream()
        try:
            s.set_option("language", language or "auto")
        except Exception:
            pass
        return s

    def result(self, stream) -> str:
        """当前预览文本（可能还会被后续音频改写）。"""
        try:
            text = self._rec.get_result(stream)
        except Exception:
            return ""
        if isinstance(text, dict):            # 个别版本返回结构化结果
            text = text.get("text", "")
        return _clean(text or "")

    def feed(self, stream, samples: np.ndarray) -> str:
        """喂一段 16kHz 单声道 float32；顺手解完所有已就绪的块，返回当前预览。"""
        if samples is not None and len(samples):
            a = np.ascontiguousarray(samples, dtype=np.float32)
            stream.accept_waveform(SAMPLE_RATE, a)
        while self._rec.is_ready(stream):
            self._rec.decode_stream(stream)
        return self.result(stream)

    def finish(self, stream) -> str:
        """收句：冲输入、解完余下的块，返回定稿文本。"""
        stream.input_finished()
        while self._rec.is_ready(stream):
            self._rec.decode_stream(stream)
        return self.result(stream)

    # ---------------- 整句兼容接口 ----------------
    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   use_vad: bool = True, prompt: str | None = None) -> dict:
        """和 AsrEngine.transcribe 同签名：喂完整段，一次性拿结果。"""
        t0 = time.perf_counter()
        s = self.create_stream(language)
        self.feed(s, np.asarray(audio, dtype=np.float32))
        text = self.finish(s)
        self.last_ms = (time.perf_counter() - t0) * 1000
        self.last_lang = (language or detect(text) or "").lower()
        return {"text": text, "lang": self.last_lang, "prob": 0.0,
                "ms": self.last_ms}

    def warmup(self) -> None:
        """空跑一小段，先把 ONNX 会话的首次分配摊掉。"""
        try:
            s = self.create_stream(None)
            self.feed(s, np.zeros(int(0.3 * SAMPLE_RATE), dtype=np.float32))
            self.finish(s)
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._rec = None


def load_asr(model_id: str, device: str = "cpu", threads: int = 0) -> StreamingAsrEngine:
    from .models.registry import by_id
    spec = by_id(model_id)
    if spec is None or spec.kind != "asr":
        raise ValueError(f"未知的语音模型：{model_id}")
    return StreamingAsrEngine(spec, device=device, threads=threads)