"""麦克风采集与断句。

Whisper 只吃 16kHz 单声道。多数麦克风在 PortAudio 上并不接受 16kHz
（WASAPI 会直接报 Invalid sample rate），所以这里先试 16k，不行就按设备
默认采样率打开，再自己降到 16k。降采样用「盒式平均 + 线性插值」，对语音
足够，也避免为了重采样再引一个依赖。

断句用自己写的能量 VAD：不引第三方 VAD 依赖，也不再受 10/20/30ms
帧长的限制。判据是「比最近 2 秒的最安静点高 N dB」，静音段立刻收句。

采集在 PortAudio 的线程里跑，只往队列里丢帧；断句与识别在语音工作线程，
这样麦克风的回调永远不阻塞（阻塞会导致丢帧与爆音）。
"""
from __future__ import annotations

import math
import queue
import threading
import time
from collections import deque

import numpy as np

SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME = SAMPLE_RATE * FRAME_MS // 1000     # 480 点

# 灵敏度 → 触发门限（比底噪高多少 dB）
SENSITIVITY = {"high": 7.0, "normal": 10.0, "low": 15.0}

_MIC_TIP = ("打不开麦克风。依次检查：① Windows 设置 → 隐私和安全性 → 麦克风 → "
            "打开「麦克风访问」和「允许桌面应用访问你的麦克风」；② 有没有别的软件"
            "（会议、录音、直播）正独占它；③ 换一个设备试试。")


def mic_block_reason() -> str:
    """Windows 隐私设置把桌面程序挡在麦克风外面时返回说明，否则返回空串。

    这条只在「一个设备都打不开」时给提示用：注册表里 NonPackaged=Deny
    说明设置层面就禁了，用户光看 PortAudio 的报错根本猜不到。
    """
    try:
        import winreg
        root = (r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager"
                r"\ConsentStore\microphone")
        vals: list[str] = []
        for sub in ("", r"\NonPackaged"):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root + sub) as key:
                    vals.append(str(winreg.QueryValueEx(key, "Value")[0]))
            except OSError:
                continue
        if vals and "Deny" in vals:
            return ("Windows 禁止了桌面程序使用麦克风。到 设置 → 隐私和安全性 → 麦克风，"
                    "打开「允许桌面应用访问你的麦克风」，再点开始收听。")
    except Exception:
        pass
    return ""


def list_input_devices() -> list[tuple[int, str]]:
    """可用的录音设备。返回 (索引, 显示名)。没有麦克风时返回空列表。

    WASAPI 排在最前：它延迟最低，也不会因为 MME 的采样率限制打不开。
    """
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        hosts = sd.query_hostapis()
    except Exception:
        return []
    out: list[tuple[int, str]] = []
    for i, d in enumerate(devs):
        try:
            if int(d.get("max_input_channels", 0)) < 1:
                continue
            host = hosts[d["hostapi"]]["name"] if hosts else ""
            out.append((i, f"{d['name']}  ·  {host}"))
        except Exception:
            continue
    out.sort(key=lambda item: (0 if "WASAPI" in item[1] else 1, item[0]))
    return out


def list_output_devices() -> list[str]:
    """可做回环录制的扬声器名。soundcard 缺失时返回空列表。"""
    try:
        import soundcard as sc
        return [s.name for s in sc.all_speakers()]
    except Exception:
        return []


def loopback_available() -> bool:
    try:
        import soundcard  # noqa: F401
        return bool(list_output_devices())
    except Exception:
        return False


def _drain_queue(q: queue.Queue) -> None:
    """把队列里上一轮的残留帧倒掉。

    停止前队列里可能积着几秒旧音频（Loopback 300 帧 / Mic 200 帧），重启后
    不清就会被断句器当成"刚说的话"，识别出一段幽灵字幕。
    """
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            return


class LoopbackCapture:
    """录「电脑正在放的声音」（WASAPI 回环），用来听队友的语音。

    回环拿到的是整个输出混音，游戏音效、音乐、队友语音都在里面，所以
    断句之后还要过一遍 speech_like 粗筛。soundcard 的 record() 是阻塞的，
    放到自己的泵线程里，对外仍然是非阻塞的 drain()。
    """

    def __init__(self, speaker_name: str | None = None):
        self.speaker_name = speaker_name or ""
        self._q: queue.Queue = queue.Queue(maxsize=300)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._rec = None
        self.rate = SAMPLE_RATE
        self._resampler: _Resampler | None = None
        self.dropped = 0
        self.actual_name = ""
        self.error = ""

    def _pump(self) -> None:
        try:
            import soundcard as sc
            spk = None
            if self.speaker_name:
                for s in sc.all_speakers():
                    if self.speaker_name in s.name or s.name in self.speaker_name:
                        spk = s
                        break
            spk = spk or sc.default_speaker()
            self.actual_name = spk.name
            mic = sc.get_microphone(str(spk.name), include_loopback=True)
            for rate in (SAMPLE_RATE, 48000):
                try:
                    rec = mic.recorder(samplerate=rate, channels=1,
                                       blocksize=FRAME if rate == SAMPLE_RATE else 4800)
                    rec.__enter__()
                    self._rec = rec
                    self.rate = rate
                    self._resampler = None if rate == SAMPLE_RATE else _Resampler(rate)
                    break
                except Exception as exc:
                    self.error = f"{type(exc).__name__}: {exc}"
            if self._rec is None:
                self._stop.set()
                return
            block = FRAME if self.rate == SAMPLE_RATE else 4800
            while not self._stop.is_set():
                data = self._rec.record(numframes=block)
                mono = np.asarray(data, dtype=np.float32).reshape(-1)
                for fr in (self._resampler.process(mono) if self._resampler else [mono]):
                    try:
                        self._q.put_nowait(fr)
                    except queue.Full:
                        self.dropped += 1
                        try:
                            self._q.get_nowait()       # 丢最旧
                        except queue.Empty:
                            continue
                        try:
                            self._q.put_nowait(fr)     # 新的必须进去
                        except queue.Full:
                            pass
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            if self._rec is not None:
                try:
                    self._rec.__exit__(None, None, None)
                except Exception:
                    pass
                self._rec = None

    def start(self) -> None:
        import soundcard  # noqa: F401  缺依赖时在这里报，交给上层提示
        old = self._thread
        if old is not None and old.is_alive():
            # 叠第二个泵会抢同一个回环设备，老泵退出时还会把新 recorder 关掉
            raise RuntimeError("上一路系统声音采集还在收尾，请稍后再试")
        self._stop.clear()
        _drain_queue(self._q)
        self._thread = threading.Thread(target=self._pump, name="loopback", daemon=True)
        self._thread.start()
        # 等第一块数据，确认真的开了；打不开就把错误抛回调用方
        for _ in range(50):
            time.sleep(0.02)
            if self._q.qsize() or self._stop.is_set():
                break
        if self._stop.is_set() and not self._q.qsize():
            raise RuntimeError(self.error or "系统声音回环打不开（检查默认播放设备）")

    def drain(self, max_frames: int = 64) -> list[np.ndarray]:
        frames: list[np.ndarray] = []
        while len(frames) < max_frames:
            try:
                frames.append(self._q.get_nowait())
            except queue.Empty:
                break
        return frames

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        # 没退干净的泵留着句柄：它可能正卡在 record() 里，丢掉句柄就再也等
        # 不到它，下一次 start() 还会叠出第二个泵。
        if t is None or not t.is_alive():
            self._thread = None


class _Resampler:
    """任意采样率 → 16kHz 单声道，输出严格 480 点一帧。

    盒式平均先把高频压下去（否则 44.1k/48k 的高频会折回到语音带里），
    再线性插值取点。状态跨块保留，所以块边界不会出现咔哒声。
    """

    def __init__(self, in_rate: int):
        self.step = max(1.0, float(in_rate) / SAMPLE_RATE)
        self.k = max(1, int(round(self.step)))
        self.pos = 0.0
        self.buf = np.zeros(0, dtype=np.float32)
        self._out = np.zeros(0, dtype=np.float32)

    def process(self, block: np.ndarray) -> list[np.ndarray]:
        if abs(self.step - 1.0) < 1e-6:
            data = block.astype(np.float32, copy=False)
        else:
            if self.k > 1:      # 简单低通，块内滑窗平均
                kernel = np.ones(self.k, dtype=np.float32) / self.k
                data = np.convolve(block.astype(np.float32, copy=False),
                                   kernel, mode="same")
            else:
                data = block.astype(np.float32, copy=False)
        self.buf = np.concatenate([self.buf, data])
        if len(self.buf) < 2:
            return []
        idx = np.arange(self.pos, len(self.buf) - 1, self.step, dtype=np.float64)
        if idx.size:
            got = np.interp(idx, np.arange(len(self.buf), dtype=np.float64), self.buf)
            self._out = np.concatenate([self._out, got.astype(np.float32)])
        # 丢掉已经取过的部分，pos 折算到新缓冲区
        keep_from = int(math.floor(idx[-1])) if idx.size else 0
        self.pos = (self.pos + self.step * idx.size) - keep_from
        self.buf = self.buf[keep_from:]

        frames: list[np.ndarray] = []
        while len(self._out) >= FRAME:
            frames.append(self._out[:FRAME].copy())
            self._out = self._out[FRAME:]
        return frames


class MicCapture:
    """16kHz 单声道采集。读线程负责把队列里的帧搬走，队列满就丢最旧一帧。"""

    def __init__(self, device: int | None = None):
        self.device = device
        self._q: queue.Queue = queue.Queue(maxsize=200)   # 约 6 秒
        self._stream = None
        self._resampler: _Resampler | None = None
        self.rate = SAMPLE_RATE
        self.dropped = 0

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001
        try:
            mono = indata[:, 0].copy()
            if self._resampler is None:
                self._push([mono])
            else:
                self._push(self._resampler.process(mono))
        except Exception:
            self.dropped += 1

    def _push(self, frames: list[np.ndarray]) -> None:
        for fr in frames:
            try:
                self._q.put_nowait(fr)
            except queue.Full:
                self.dropped += 1
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._q.put_nowait(fr)
                except queue.Full:
                    pass

    def _open(self, sd, device, rate: int):
        stream = sd.InputStream(
            samplerate=rate,
            channels=1,
            dtype="float32",
            blocksize=FRAME if rate == SAMPLE_RATE else 0,
            device=device,
            callback=self._callback,
        )
        stream.start()
        return stream

    def start(self) -> None:
        import sounddevice as sd
        self._stream = None
        self._resampler = None
        self.rate = SAMPLE_RATE
        errors: list[str] = []
        _drain_queue(self._q)

        # 候选：指定设备优先；没指定就先系统默认，再按枚举顺序找能开的
        cands: list[int | None] = []
        if self.device is not None:
            cands.append(self.device)
        else:
            try:
                default_in = sd.default.device[0]
                if default_in is not None and int(default_in) >= 0:
                    cands.append(int(default_in))
            except Exception:
                pass
            cands.extend(i for i, _ in list_input_devices())
            cands.append(None)

        seen: set[int | None] = set()
        for dev in cands:
            if dev in seen:
                continue
            seen.add(dev)
            try:
                info = sd.query_devices(dev, "input")
                native = int(round(float(info.get("default_samplerate") or SAMPLE_RATE)))
            except Exception:
                native = SAMPLE_RATE
            for rate in ([SAMPLE_RATE] if native == SAMPLE_RATE else [SAMPLE_RATE, native]):
                try:
                    self._stream = self._open(sd, dev, rate)
                    self.rate = rate
                    if rate != SAMPLE_RATE:
                        self._resampler = _Resampler(rate)
                    self.device = dev
                    return
                except Exception as exc:
                    errors.append(f"[{dev}@{rate}] {exc}")

        tip = mic_block_reason()
        detail = errors[0] if errors else "没有找到输入设备"
        raise RuntimeError(tip or f"{_MIC_TIP}\n（{detail}）")

    def read(self, max_frames: int = 8, timeout: float = 0.1) -> list[np.ndarray]:
        frames: list[np.ndarray] = []
        try:
            frames.append(self._q.get(timeout=timeout))
        except queue.Empty:
            return frames
        while len(frames) < max_frames:
            try:
                frames.append(self._q.get_nowait())
            except queue.Empty:
                break
        return frames

    def drain(self, max_frames: int = 64) -> list[np.ndarray]:
        """非阻塞取帧。多个音源同时跑时用它轮询，避免某个设备把循环拖住。"""
        frames: list[np.ndarray] = []
        while len(frames) < max_frames:
            try:
                frames.append(self._q.get_nowait())
            except queue.Empty:
                break
        return frames

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class Segmenter:
    """能量断句：把连续帧切成一句一句的语音。

    - 起始：连续 2 帧超过门限（单帧毛刺不算开口）
    - 结束：静音累计到 silence 秒；最长 max_speech 秒强制收句
    - 预卷：把开口前 0.3 秒也带上，否则句首辅音会被切掉
    - hold：按住说话（PTT）时由外部直接指定「正在说」，不看门限
    """

    def __init__(self, sensitivity: str = "normal", silence: float = 0.65,
                 min_speech: float = 0.30, max_speech: float = 15.0,
                 preroll: float = 0.30):
        self.offset_db = SENSITIVITY.get(sensitivity, 10.0)
        self.silence_frames = max(1, int(silence * 1000 / FRAME_MS))
        self.min_frames = max(1, int(min_speech * 1000 / FRAME_MS))
        self.max_frames = max(self.min_frames, int(max_speech * 1000 / FRAME_MS))
        self._pre = deque(maxlen=max(1, int(preroll * 1000 / FRAME_MS)))
        self._hist = deque(maxlen=int(2000 / FRAME_MS))   # 2 秒底噪窗
        self._buf: list[np.ndarray] = []
        self._hot = 0
        self._quiet = 0
        self._voiced = 0
        self._in = False
        self.last_db = -90.0
        self.last_thr = -60.0

    # ---------------- 内部 ----------------
    def _db(self, frame: np.ndarray) -> float:
        rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64))) + 1e-9)
        return 20.0 * math.log10(rms)

    def _threshold(self, db: float) -> float:
        self._hist.append(db)
        floor = min(self._hist) if self._hist else db
        # 底噪极低（专业声卡、静音房）时不要把门限压得太低，否则呼吸声也触发
        return max(floor + self.offset_db, -60.0)

    def _start(self, frame: np.ndarray) -> None:
        self._in = True
        self._buf = list(self._pre)
        if not self._buf or self._buf[-1] is not frame:
            self._buf.append(frame)
        self._pre.clear()
        self._voiced = 2
        self._quiet = 0

    def _finish(self) -> np.ndarray | None:
        self._in = False
        self._hot = 0
        if self._voiced < self.min_frames or not self._buf:
            self._buf = []
            return None
        audio = np.concatenate(self._buf)
        self._buf = []
        return audio

    # ---------------- 对外 ----------------
    def push(self, frame: np.ndarray, hold: bool = False) -> np.ndarray | None:
        """喂一帧；返回一段说完的语音（np.float32）或 None。"""
        db = self._db(frame)
        self.last_db = db
        thr = self._threshold(db)
        self.last_thr = thr

        if not self._in:
            self._pre.append(frame)
            if hold:
                self._start(frame)
                return None
            if db > thr:
                self._hot += 1
                if self._hot >= 2:
                    self._start(frame)
            else:
                self._hot = 0
            return None

        # 已在说话
        if hold or db > thr - 4.0:
            self._voiced += 1
            self._quiet = 0
            if not hold or self._buf[-1] is not frame:
                self._buf.append(frame)
        else:
            self._quiet += 1
            self._buf.append(frame)
            if self._quiet >= self.silence_frames:
                return self._finish()
        if self._voiced >= self.max_frames:
            return self._finish()
        return None

    def release(self) -> np.ndarray | None:
        """PTT 松手：立刻收句。"""
        return self._finish() if self._in else None

    def flush(self) -> np.ndarray | None:
        return self._finish() if self._in else None

    def peek(self) -> np.ndarray | None:
        """当前还没收句的这段语音（含预卷）；空闲时返回 None。

        流式识别起句时要把预卷和已进缓冲的帧一次补喂进去。只在起句时调一次，
        不要每帧都调——每帧 concat 整段缓冲是 O(n²) 的内存拷贝。
        """
        if not self._in or not self._buf:
            return None
        if len(self._buf) == 1:
            return self._buf[0]
        return np.concatenate(self._buf)

    @property
    def speaking(self) -> bool:
        return self._in


def speech_like(seg: np.ndarray, sr: int = SAMPLE_RATE) -> bool:
    """粗筛「像不像人说话」，只用于系统回环，麦克风不走这一步。

    回环里混着枪声、爆炸、脚步、BGM，能量 VAD 挡不住：枪声同样很响。
    真正的人声集中 200–3400 Hz、有稳定的过零率、并且能持续几百毫秒；
    瞬态噪声是宽带的、过零率极高且只有几十毫秒。这里按帧算「语音带占
    总能量比例」，再看合格帧是否成片出现。

    说明白点：它挡得住枪声和爆炸，挡不住带人声的 BGM 和过场动画——
    那需要真正的声源分离模型，不在本项目范围内。
    """
    if seg.size < int(0.3 * sr):
        return False
    frames = seg[: len(seg) // FRAME * FRAME].reshape(-1, FRAME)
    if frames.shape[0] < 4:
        return False
    window = np.hanning(FRAME).astype(np.float32)
    win = frames * window[None, :]
    power = np.abs(np.fft.rfft(win, axis=1)) ** 2
    freqs = np.fft.rfftfreq(FRAME, 1.0 / sr)
    band = (freqs >= 200) & (freqs <= 3400)
    total = (freqs >= 60) & (freqs <= 7000)
    band_ratio = power[:, band].sum(axis=1) / (power[:, total].sum(axis=1) + 1e-12)

    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)
    peak = float(rms.max())
    if peak <= 0:
        return False
    zcr = (np.abs(np.diff(np.signbit(frames), axis=1))).mean(axis=1)

    voiced = rms > max(0.012, peak * 0.08)
    good = voiced & (band_ratio > 0.45) & (zcr > 0.004) & (zcr < 0.32)
    if good.sum() < 4:
        return False
    return float(good.sum()) / max(1, voiced.sum()) >= 0.45
