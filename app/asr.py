"""本地语音识别：faster-whisper（CTranslate2）封装。

模型是 CTranslate2 格式，由「模型」页下载（hf-mirror 镜像、断点续传），
落在 models/asr/<id>。加载与推理都不联网，音频不出本机。

为什么不用 OpenAI whisper 原版：PyTorch 版 3 秒音频在 CPU 上要 2–4 秒，
CTranslate2 的 int8 只要 0.6–1.2 秒，实时字幕的账才算得平。
"""
from __future__ import annotations

import os
import re
import threading
import time

import numpy as np

from .models.registry import ModelSpec, by_id

_CJK_GAP = re.compile(r"(?<=[\u3400-\u9fff\u3040-\u30ff])\s+(?=[\u3400-\u9fff\u3040-\u30ff])")
_SPACES = re.compile(r"\s{2,}")


def cuda_devices() -> int:
    """CUDA 可用显卡数。ctranslate2 的 Windows 包要另外放 cuBLAS/cuDNN，
    所以这里只报数量，真正切换由用户显式选择，失败再退回 CPU。"""
    try:
        import ctranslate2
        return int(ctranslate2.get_cuda_device_count())
    except Exception:
        return 0


def tidy(text: str, lang: str = "") -> str:
    """整理识别结果。

    Whisper 在中文里常按 token 断出多余空格（"我们 需要 更 多"），
    直接上屏很难看，还会把译文切碎；英文则必须保留词间空格。
    """
    t = (text or "").strip()
    if not t:
        return ""
    if lang.startswith("zh") or lang == "ja":
        t = _CJK_GAP.sub("", t)
        t = _SPACES.sub(" ", t)
    return t.strip()


class AsrEngine:
    """一个已加载的 Whisper 实例。transcribe 内部串行，外部可多线程调用。"""

    def __init__(self, spec: ModelSpec, device: str = "cpu", threads: int = 0,
                 warmup: bool = True):
        from faster_whisper import WhisperModel

        if not spec.installed:
            raise FileNotFoundError(f"{spec.name} 尚未下载")
        self.spec = spec
        self.backend = "cpu"
        self.last_ms = 0.0
        self.last_lang = ""
        self.last_prob = 0.0
        self._lock = threading.Lock()
        # CTranslate2 默认只给 4 线程：5.7 秒中文要 1.7–2.2 秒。
        # 给到 8 线程是 1.2 秒，12 线程收益已经很小，再高只是白占核心。
        threads = threads or min(8, max(2, (os.cpu_count() or 4)))

        # CUDA 失败不算错误，退 CPU 继续跑；只有 CPU 也起不来才抛。
        order = ["cuda", "cpu"] if device == "cuda" else ["cpu"]
        last: Exception | None = None
        for dev in order:
            try:
                self._model = WhisperModel(
                    str(spec.dir),
                    device=dev,
                    compute_type="float16" if dev == "cuda" else "int8",
                    cpu_threads=threads or 0,
                    num_workers=1,
                    local_files_only=True,
                )
                self.backend = dev
                break
            except Exception as exc:      # noqa: PERF203
                last = exc
                self._model = None
        if self._model is None:
            raise RuntimeError(f"{spec.name} 加载失败：{type(last).__name__}: {last}")

        if warmup:
            self.warmup()

    def warmup(self) -> None:
        """空跑一小段，把首帧的解码图与内存池先摊掉，避免第一句卡 2 秒。"""
        try:
            self.transcribe(np.zeros(16000 // 2, dtype=np.float32), language="en",
                            use_vad=False)
        except Exception:
            pass

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   use_vad: bool = True, prompt: str | None = None) -> dict:
        """audio：16kHz 单声道 float32，范围 -1..1。

        返回 {text, lang, prob, ms}。语言给 None 时让模型自己判。
        """
        a = np.ascontiguousarray(audio, dtype=np.float32)
        t0 = time.perf_counter()
        with self._lock:
            segs, info = self._model.transcribe(
                a,
                language=language or None,
                beam_size=1,
                best_of=1,
                temperature=0.0,
                condition_on_previous_text=False,
                without_timestamps=True,
                vad_filter=use_vad,
                vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 60},
                initial_prompt=prompt,
            )
            text = "".join(s.text for s in segs)
        self.last_ms = (time.perf_counter() - t0) * 1000
        self.last_lang = getattr(info, "language", "") or ""
        self.last_prob = float(getattr(info, "language_probability", 0.0) or 0.0)
        return {
            "text": tidy(text, self.last_lang),
            "lang": self.last_lang,
            "prob": self.last_prob,
            "ms": self.last_ms,
        }

    def close(self) -> None:
        self._model = None


def load_asr(model_id: str, device: str = "cpu", threads: int = 0) -> AsrEngine:
    spec = by_id(model_id)
    if spec is None or spec.kind != "asr":
        raise ValueError(f"未知的语音模型：{model_id}")
    return AsrEngine(spec, device=device, threads=threads)