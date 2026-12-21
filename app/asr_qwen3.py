"""高精度整句语音识别：Qwen3-ASR 0.6B（sherpa-onnx 离线 ONNX）。

为什么要它：Nemotron 3.5 流式 0.6B 胜在「边说边出灰字」，但它是 40 locale 的
折中模型——中文属宽覆盖档、日语在自带样例上会错字（「通のではなく」）。
Qwen3-ASR 0.6B 是专门的 ASR 模型（30 语种 + 22 种中文方言），Apache-2.0，
中文/日语明显更准，适合当「准度优先」的整句备选。

和 StreamingAsrEngine 的区别：
- 离线接口是「一段音频 → 一段文本」，没有 partial 灰字；收句后才识别；
- 模型用 `OfflineRecognizer.from_qwen3_asr` 加载：conv_frontend + encoder
  + decoder(KV cache LLM) + tokenizer 目录，int8 约 0.99GB；
- 同样不引 torch：直接复用已有的 sherpa-onnx 进程内推理，固定 CPU，
  显卡留给 Hy-MT3 翻译。语种由模型自己判（不接收语言提示）。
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


class Qwen3AsrEngine:
    """Qwen3-ASR 0.6B（sherpa-onnx OfflineRecognizer）封装。"""

    supports_streaming = False
    files = ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx",
             "tokenizer/vocab.json", "tokenizer/merges.txt",
             "tokenizer/tokenizer_config.json")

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
        threads = threads or min(8, max(4, (os.cpu_count() or 4)))

        try:
            self._rec = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=str(d / "conv_frontend.onnx"),
                encoder=str(d / "encoder.int8.onnx"),
                decoder=str(d / "decoder.int8.onnx"),
                tokenizer=str(d / "tokenizer"),
                num_threads=threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
                provider="cpu",
                max_new_tokens=512,
            )
        except Exception as exc:
            self._rec = None
            raise RuntimeError(
                f"{spec.name} 加载失败：{type(exc).__name__}: {exc}") from exc
        if warmup:
            self.warmup()

    def warmup(self) -> None:
        """空跑半秒静音，把解码器首次分配摊掉，免得第一句多等一两秒。"""
        try:
            self.transcribe(np.zeros(int(0.5 * SAMPLE_RATE), dtype=np.float32),
                            use_vad=False)
        except Exception:
            pass

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   use_vad: bool = True, prompt: str | None = None) -> dict:
        """与 AsrEngine.transcribe 同签名：audio 为 16k 单声道 float32。

        Qwen3-ASR 自带语种判定，language 参数只为接口兼容（不传给模型）；
        返回的 lang 先用调用方指定的，没指定就用文本检测补一个。
        """
        a = np.ascontiguousarray(audio, dtype=np.float32)
        t0 = time.perf_counter()
        with self._lock:
            stream = self._rec.create_stream()
            stream.accept_waveform(SAMPLE_RATE, a)
            self._rec.decode_stream(stream)
            res = stream.result
        if isinstance(res, dict):
            raw = res.get("text", "")
        else:
            raw = getattr(res, "text", "") or ""
        ms = (time.perf_counter() - t0) * 1000
        lang = (language or detect(raw) or "").lower()
        text = tidy(raw, lang)
        self.last_ms = ms
        self.last_lang = lang
        self.last_prob = 0.0
        return {"text": text, "lang": lang, "prob": 0.0, "ms": ms}

    def close(self) -> None:
        with self._lock:
            self._rec = None


def load_qwen3_asr(model_id: str, device: str = "cpu",
                   threads: int = 0) -> Qwen3AsrEngine:
    from .models.registry import by_id
    spec = by_id(model_id)
    if spec is None or spec.kind != "asr":
        raise ValueError(f"未知的语音模型：{model_id}")
    return Qwen3AsrEngine(spec, device=device, threads=threads)