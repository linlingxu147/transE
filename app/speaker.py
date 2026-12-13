"""说话人识别：声纹嵌入 + 在线聚类，用来在游戏语音里分清「谁在说话」。

模型用 3D-Speaker 的 CAM++（中英通用，192 维）。它吃的是 80 维 Kaldi fbank，
所以这里自己算 fbank：只为这一个模型引 kaldi-native-fbank 不值当，而
fbank 本身只有「分帧 → 预加重 → 加窗 → FFT → mel 滤波 → log」几步。

嵌入做 L2 归一化后直接比余弦。聚类用增量质心：新句子先和已有说话人比，
超过阈值就并到最近的那个并更新质心（滑动平均），否则开一个新说话人。
游戏语音是回合制的，一人一句，这种在线聚类够用，也不用攒满整段再跑
离线的 diarization。
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
FRAME_LEN = 400          # 25 ms
FRAME_SHIFT = 160        # 10 ms
N_MELS = 80
PREEMPH = 0.97

# 同一人不同句子的余弦通常在 0.6–0.9，不同人 0.0–0.45。
# 0.52 是留了口的中间值：宁可多分出一个人，也别把两个人并成一个。
SAME_SPEAKER = 0.52
MIN_SECONDS = 0.45       # 太短的句子声纹不稳，不参与判定


def _mel_filterbank(sr: int, n_fft: int, n_mels: int,
                    low_freq: float = 20.0, high_freq: float = 0.0) -> np.ndarray:
    """Kaldi 风格的三角 mel 滤波器组，形状 (n_mels, n_fft//2+1)。"""
    high = high_freq if high_freq > 0 else sr / 2 + high_freq

    def hz_to_mel(f):
        return 1127.0 * np.log(1.0 + np.asarray(f, dtype=np.float64) / 700.0)

    def mel_to_hz(m):
        return 700.0 * (np.exp(np.asarray(m, dtype=np.float64) / 1127.0) - 1.0)

    mel_lo, mel_hi = hz_to_mel(low_freq), hz_to_mel(high)
    # n_mels+2 个等间距 mel 点，中间那些就是各滤波器的中心
    mels = np.linspace(mel_lo, mel_hi, n_mels + 2)
    freqs = mel_to_hz(mels)
    bins = np.floor((n_fft + 1) * freqs / sr).astype(int)
    bins = np.clip(bins, 0, n_fft // 2)

    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float64)
    for i in range(n_mels):
        left, center, right = bins[i], bins[i + 1], bins[i + 2]
        if center == left:
            center = left + 1
        if right == center:
            right = center + 1
        for j in range(left, center):
            if center > left:
                fb[i, j] = (j - left) / (center - left)
        for j in range(center, right):
            if right > center:
                fb[i, j] = (right - j) / (right - center)
    return fb


def kaldi_fbank(x: np.ndarray, sr: int = SAMPLE_RATE,
                n_mels: int = N_MELS) -> np.ndarray:
    """16kHz 单声道 float32 → (T, 80) 对数 mel。无 dither，供推理用。"""
    if sr != SAMPLE_RATE:
        raise ValueError(f"fbank 只接受 16kHz，收到 {sr}")
    x = np.asarray(x, dtype=np.float64).reshape(-1)
    if x.size < FRAME_LEN:
        x = np.pad(x, (0, FRAME_LEN - x.size))
    # 预加重：首个样本按 1-k 缩放，和 Kaldi 一致
    emph = np.empty_like(x)
    emph[0] = x[0] * (1.0 - PREEMPH)
    emph[1:] = x[1:] - PREEMPH * x[:-1]

    n_frames = 1 + (x.size - FRAME_LEN) // FRAME_SHIFT
    idx = np.arange(FRAME_LEN)[None, :] + FRAME_SHIFT * np.arange(n_frames)[:, None]
    frames = emph[idx]
    frames -= frames.mean(axis=1, keepdims=True)      # 去直流

    n = np.arange(FRAME_LEN)
    window = np.power(0.5 - 0.5 * np.cos(2 * np.pi * n / (FRAME_LEN - 1)), 0.85)
    frames *= window[None, :]

    n_fft = 512
    spec = np.fft.rfft(frames, n=n_fft)
    power = spec.real ** 2 + spec.imag ** 2

    fb = _mel_filterbank(sr, n_fft, n_mels)
    mel = power @ fb.T
    return np.log(np.maximum(mel, 1e-10)).astype(np.float32)


def normalize_features(feat: np.ndarray) -> np.ndarray:
    """模型元数据要求 global-mean：整句减均值，压掉声道/增益差异。"""
    return feat - feat.mean(axis=0, keepdims=True)


class SpeakerEmbedder:
    """CAM++ 声纹提取。模型缺失时抛异常，由调用方降级成「不分人」。"""

    def __init__(self, path: str | Path, threads: int | None = None):
        import onnxruntime as ort
        self.path = Path(path)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads or min(4, max(1, (os.cpu_count() or 4) // 2))
        opts.log_severity_level = 3
        self.sess = ort.InferenceSession(str(self.path), sess_options=opts,
                                         providers=["CPUExecutionProvider"])
        self.input = self.sess.get_inputs()[0].name

    def embed(self, audio: np.ndarray) -> np.ndarray:
        """一段 16kHz 单声道音频 → 单位长度的 192 维向量。"""
        feat = normalize_features(kaldi_fbank(audio))
        out = self.sess.run(None, {self.input: feat[None, :, :]})[0]
        v = np.asarray(out, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else v

    @staticmethod
    def cosine(a: np.ndarray, b: np.ndarray) -> float:
        return float(np.dot(a, b))

    def close(self) -> None:
        self.sess = None


class SpeakerBook:
    """在线说话人簿。只存质心和句数，不存音频。"""

    def __init__(self, threshold: float = SAME_SPEAKER, max_speakers: int = 4):
        self.threshold = threshold
        self.max_speakers = max_speakers
        self.centroids: list[np.ndarray] = []
        self.counts: list[int] = []

    def reset(self) -> None:
        self.centroids.clear()
        self.counts.clear()

    def match(self, emb: np.ndarray) -> tuple[int, float]:
        """不登记，只问「最像谁」。返回 (-1, 0) 表示谁都不像。"""
        best, best_sim = -1, 0.0
        for i, c in enumerate(self.centroids):
            sim = float(np.dot(emb, c))
            if sim > best_sim:
                best, best_sim = i, sim
        if best >= 0 and best_sim >= self.threshold:
            return best, best_sim
        return -1, best_sim

    def add(self, emb: np.ndarray) -> int:
        """归到最近的说话人，或者新建一个。返回说话人序号。"""
        idx, _ = self.match(emb)
        if idx >= 0:
            n = self.counts[idx]
            merged = self.centroids[idx] * n + emb
            norm = float(np.linalg.norm(merged))
            self.centroids[idx] = merged / norm if norm > 0 else merged
            self.counts[idx] = n + 1
            return idx
        if len(self.centroids) >= self.max_speakers:
            # 满了就并到最近的一个，不无限膨胀
            best = max(range(len(self.centroids)),
                       key=lambda i: float(np.dot(emb, self.centroids[i])))
            return best
        self.centroids.append(emb.astype(np.float32).copy())
        self.counts.append(1)
        return len(self.centroids) - 1

    def label(self, idx: int) -> str:
        return f"说话人 {idx + 1}" if idx >= 0 else "未知"


def label_of(idx: int, source: str = "loop") -> str:
    """给界面用的完整称呼：麦克风来的就是「我」。"""
    if source == "mic":
        return "我"
    return f"说话人 {idx + 1}" if idx >= 0 else "未知"
