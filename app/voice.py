"""语音链路：麦克风 / 系统回环 → 断句 → 说话人 → 本地 ASR → 本地 NMT。

一次开口就是一次事务：识别出原文 → 翻成目标语 → 发一条 result 给界面。
识别和翻译都在本机跑，出网只发生在下载模型的时候。

流式识别（Nemotron 3.5，见 asr_stream.py）还会多发一条 partial：边说边
把当前预览（字幕条灰字）推给界面；等 Segmenter 收句（静音 / 松开 F8 /
到最长时长）再定稿送翻译。整句识别（Qwen3-ASR 0.6B，见 asr_qwen3.py；
或 Whisper）没有 partial，只在收句后出结果。
语向支持中 / 英 / 日 / 俄 任意两两互译；自动判断时：中文→英文，其他→中文。

两个音源各管一件事，这也是游戏里唯一靠谱的「语音分离」：
- 麦克风 = 我。我说的话按当前语向翻，可选打进聊天框。
- 系统回环 = 电脑正在放的声音，包含队友语音。队友说的是反方向，只上字幕。
游戏把所有人的语音混成一路输出，真正把「谁在说话」分开要靠声纹聚类，
所以回环这一段先过音效筛，再做说话人判定，锁定对话人后只翻他。

翻译引擎的选择顺序：当前实时翻译引擎（若语向吃得下）→ 共享服务里已驻留的
多语引擎 → 语音专用模型（配置指定或按语向自动挑已安装的）→ 词表/缓存兜底。
"""
from __future__ import annotations

import ctypes
import inspect
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, Signal

from . import audio, typer
from .asr import AsrEngine
from .asr_qwen3 import Qwen3AsrEngine
from .asr_stream import StreamingAsrEngine
from .langdetect import detect
from .models import by_id, for_pair, load_local
from .speaker import SpeakerBook, SpeakerEmbedder, label_of
from .translate import degenerate

# 核心四语：中 / 英 / 日 / 俄，任意两两互译，另留 auto 自动判断。
CORE_LANGS = ("zh", "en", "ja", "ru")
LANG_NAMES = {"zh": "中文", "en": "英文", "ja": "日语", "ru": "俄语"}
# 顺序就是界面下拉的顺序：先按源语分组，再按目标语。
DIRECTIONS: dict[str, tuple[str, str]] = {
    f"{a}2{b}": (a, b) for a in CORE_LANGS for b in CORE_LANGS if a != b
}
DIRECTIONS["auto"] = ("", "")


def pair_label(src: str, tgt: str) -> str:
    """语向的显示名：中文→日语。"""
    return f"{LANG_NAMES.get(src, src)}→{LANG_NAMES.get(tgt, tgt)}"


def auto_target(src: str) -> str:
    """自动判断语向时的目标语：听中文翻英文，听到其他语言一律翻中文。"""
    return "en" if (src or "").startswith("zh") else "zh"

# 音源：mic = 我说的，loop = 电脑放的（队友）
SOURCE_LABELS = {"mic": "麦克风", "loop": "系统声音", "both": "两者"}

VK_F8 = 0x77
_user32 = ctypes.WinDLL("user32", use_last_error=True)


def _accepts_source(eng) -> bool:
    """引擎的 translate() 收不收 source= 关键字参数。

    以前靠 `except TypeError` 探测：引擎内部真正的 TypeError（参数写错、
    拿到 None）会被当成"不支持该参数"，同一句再翻一遍——慢一倍，还把真
    bug 吞掉。拿不到签名（C 扩展/包装对象）时按老行为返回 True。
    """
    try:
        params = inspect.signature(eng.translate).parameters
    except (TypeError, ValueError):
        return True
    if "source" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _key_down(vk: int) -> bool:
    return bool(_user32.GetAsyncKeyState(vk) & 0x8000)


def _release(engine) -> None:
    """换模型/退出时把旧引擎放掉：Whisper 一份几百 MB，声纹一份几十 MB，
    不释放就会和新的同时驻留。"""
    if engine is None:
        return
    try:
        engine.close()
    except Exception:
        pass


class VoiceService(QObject):
    state = Signal(str)                    # loading | listening | working | idle
    asr_loading = Signal(str)
    asr_ready = Signal(str, float)         # 模型名（含后端）, 加载毫秒
    result = Signal(str, str, str, str)    # 原文, 译文, 耗时说明, 说话人
    partial = Signal(str, str)             # 流式预览原文, 说话人（灰字）
    heard = Signal(str, str)               # 说话人, 说明（旁听，不翻译）
    speakers = Signal(object)              # [{idx,label,count,locked}]
    level = Signal(float)                  # 0..1，说话时供界面呼吸灯
    notice = Signal(str)                   # 预载进度这类非错误提示
    error = Signal(str)

    def __init__(self, cfg: dict, engine_provider, service_provider, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._engine_provider = engine_provider
        self._service_provider = service_provider
        self._asr: AsrEngine | None = None
        self._asr_key: tuple[str, str] | None = None
        self._spk: SpeakerEmbedder | None = None
        self._spk_key: str = ""
        self._book = SpeakerBook()
        self._book_lock = threading.Lock()
        self._engines: dict[str, object] = {}   # spec.id → 已加载引擎（双向各留一份）
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._holding = False
        self._state = "idle"
        self._last_skip = 0.0
        self._drop_seen: dict[str, int] = {}
        self._last_drop = 0.0

    # ---------------- 生命周期 ----------------
    def _set_state(self, name: str) -> None:
        self._state = name
        self.state.emit(name)

    @property
    def state_name(self) -> str:
        return getattr(self, "_state", "idle")

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="voice", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 3.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=wait)
        # 超时后线程还在跑就保留句柄：否则 start() 会再起一个 worker，
        # 两份音频采集同时读同一个设备。下一次 stop() 还能继续等它。
        if t is None or not t.is_alive():
            self._thread = None
        self._set_state("idle")

    def shutdown(self) -> None:
        self.stop(wait=1.0)
        with self._lock:
            for eng in self._engines.values():
                if hasattr(eng, "close"):
                    try:
                        eng.close()
                    except Exception:
                        pass
            self._engines.clear()
            _release(self._asr)
            self._asr, self._asr_key = None, None
            _release(self._spk)
            self._spk, self._spk_key = None, ""

    # ---------------- 配置读取 ----------------
    def _direction(self) -> tuple[str, str]:
        key = self.cfg.get("voice_direction", "zh2en")
        return DIRECTIONS.get(key, DIRECTIONS["zh2en"])

    def _mic_index(self) -> int | None:
        v = self.cfg.get("voice_mic")
        if v in (None, "", "-1"):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _wanted_sources(self) -> list[str]:
        key = self.cfg.get("voice_source", "mic")
        if key == "both":
            return ["mic", "loop"]
        return ["loop"] if key == "loop" else ["mic"]

    def _focus(self) -> int:
        raw = self.cfg.get("voice_focus", -1)
        if raw in (None, ""):
            return -1
        try:
            return int(raw)      # 0 是第一位说话人，不能用 `0 or -1` 吞掉
        except (TypeError, ValueError):
            return -1

    # ---------------- 模型 ----------------
    def _asr_engine(self) -> AsrEngine:
        mid = self.cfg.get("voice_asr_model") or "nemotron-3.5-streaming-0.6b"
        dev = self.cfg.get("voice_device") or "cpu"
        key = (mid, dev)
        if self._asr is not None and self._asr_key == key:
            return self._asr
        spec = by_id(mid)
        if spec is None or spec.kind != "asr":
            raise RuntimeError(f"未知的语音模型：{mid}")
        if not spec.installed:
            raise RuntimeError(f"{spec.name} 还没下载：到「模型」页下载后再开始")
        self.asr_loading.emit(spec.name)
        t0 = time.perf_counter()
        runtime = getattr(spec, "runtime", "")
        if runtime == "sherpa_stream":
            eng = StreamingAsrEngine(spec, device=dev)
        elif runtime == "sherpa_qwen3":
            eng = Qwen3AsrEngine(spec, device=dev)
        else:
            eng = AsrEngine(spec, device=dev)
        ms = (time.perf_counter() - t0) * 1000
        old, self._asr = self._asr, eng
        self._asr_key = key
        _release(old)
        where = "GPU" if eng.backend == "cuda" else "CPU"
        self.asr_ready.emit(f"{spec.name.replace(' · 语音识别', '')} · {where}", ms)
        return eng

    def _spk_engine(self) -> SpeakerEmbedder | None:
        """没装声纹模型返回 None；回环照跑，只是不区分说话人。"""
        if not self.cfg.get("voice_speaker", True):
            return None
        mid = self.cfg.get("voice_spk_model") or "campplus-zh-en"
        if self._spk is not None and self._spk_key == mid:
            return self._spk
        spec = by_id(mid)
        if spec is None or spec.kind != "spk" or not spec.installed:
            return None
        try:
            eng = SpeakerEmbedder(spec.dir / "campplus.onnx")
        except Exception as exc:
            self.notice.emit(f"声纹模型加载失败，将不区分说话人：{exc}")
            return None
        old, self._spk = self._spk, eng
        self._spk_key = mid
        _release(old)
        return eng

    # ---------------- 说话人 ----------------
    def speaker_state(self) -> list[dict]:
        focus = self._focus()
        with self._book_lock:
            return [{"idx": i, "label": label_of(i, "loop"), "count": n,
                     "locked": i == focus}
                    for i, n in enumerate(self._book.counts)]

    def set_focus(self, idx: int) -> None:
        self.cfg["voice_focus"] = int(idx)
        self.speakers.emit(self.speaker_state())

    def reset_speakers(self) -> None:
        with self._book_lock:
            self._book.reset()
        self.speakers.emit([])

    def _identify(self, utt: np.ndarray) -> tuple[int, str]:
        eng = self._spk_engine()
        if eng is None or len(utt) < int(0.45 * audio.SAMPLE_RATE):
            return -1, "对方"
        try:
            emb = eng.embed(utt)
        except Exception:
            return -1, "对方"
        with self._book_lock:
            idx = self._book.add(emb)
        self.speakers.emit(self.speaker_state())
        return idx, label_of(idx, "loop")

    # ---------------- 工作线程 ----------------
    def _run(self) -> None:
        try:
            asr = self._asr_engine()
        except Exception as exc:
            self.error.emit(str(exc))
            self._set_state("idle")
            return

        sources = self._wanted_sources()

        # 翻译引擎在开麦前先热起来。NLLB 首次加载约 9 秒，留到第一句再加载，
        # 用户看到的就是「说了半天没反应」。
        self.notice.emit("正在预热翻译引擎（首次较慢，之后常驻）…")
        warm: set[tuple[str, str]] = set()
        src_cfg, tgt_cfg = self._direction()
        if src_cfg and tgt_cfg:
            if "mic" in sources:
                warm.add((src_cfg, tgt_cfg))
            if "loop" in sources:
                warm.add((tgt_cfg, src_cfg))   # 队友那边是反方向
        else:
            warm.add(("zh", "en"))
            warm.add(("en", "zh"))
        for s, t in warm:
            try:
                self._engine_for(s, t)
            except Exception:
                pass
        self.notice.emit("")

        # 声纹：只在需要听回环时加载
        if "loop" in sources:
            if self._spk_engine() is None:
                self.notice.emit(
                    "没有说话人模型，队友的话不做区分。到「模型」页下载 "
                    "CAM++ 说话人识别（28 MB）即可分开并锁定对话人。")

        sens = self.cfg.get("voice_sensitivity", "normal")
        # 回环里垫着游戏音效，门限抬高不了太多，但至少要求更长的语音段
        sources_rt: list[dict] = []
        failed: list[str] = []
        if "mic" in sources:
            try:
                cap = audio.MicCapture(self._mic_index())
                cap.start()
                sources_rt.append({"name": "mic", "cap": cap,
                                   "seg": audio.Segmenter(sensitivity=sens), "ptt": True})
            except Exception as exc:
                failed.append(f"麦克风：{exc}")
        if "loop" in sources:
            try:
                cap = audio.LoopbackCapture(self.cfg.get("voice_loop_device") or "")
                cap.start()
                sources_rt.append({"name": "loop", "cap": cap,
                                   "seg": audio.Segmenter(sensitivity=sens,
                                                          min_speech=0.45), "ptt": False})
            except Exception as exc:
                failed.append(f"系统声音：{exc}")

        if not sources_rt:
            self.error.emit("音频设备打不开：" + "；".join(failed))
            self._set_state("idle")
            return
        if failed:
            # 一个音源坏了不该拖死另一个：把坏的写清楚，剩下的照常跑
            self.notice.emit("；".join(failed) + "。其余音源继续。")

        self._set_state("listening")
        ptt = bool(self.cfg.get("voice_ptt"))
        streaming = bool(getattr(asr, "supports_streaming", False))
        if streaming:
            for item in sources_rt:
                item["stream"] = None
                item["fed"] = 0
                item["partial"] = ""
                item["partial_at"] = 0.0
                item["t0"] = 0.0
        tick = 0
        self._drop_seen = {}        # 每轮新开的采集器，计数从 0 起
        try:
            while not self._stop.is_set():
                got = False
                for item in sources_rt:
                    frames = item["cap"].drain(48)
                    # 队列满会丢最旧的帧：识别/翻译占住本线程时必然发生。丢了
                    # 不说，用户只会看到"话被吞了一半"，只能猜是模型不行。
                    # 限流 6 秒一次，且只在真的上报时推进基线。
                    dropped = int(getattr(item["cap"], "dropped", 0) or 0)
                    if (dropped > self._drop_seen.get(item["name"], 0)
                            and time.monotonic() - self._last_drop > 6.0):
                        self._drop_seen[item["name"]] = dropped
                        self._last_drop = time.monotonic()
                        self.notice.emit(
                            f"{SOURCE_LABELS.get(item['name'], item['name'])}已丢 "
                            f"{dropped} 帧：识别跟不上时会缺字，"
                            "可换更小的语音模型或只听一路音源")
                    if not frames:
                        continue
                    got = True
                    use_ptt = ptt and item["ptt"]
                    hold = bool(_key_down(VK_F8)) if use_ptt else False
                    if use_ptt and self._holding and not hold:
                        utt = item["seg"].release()
                        self._holding = False
                        if utt is not None:
                            if streaming:
                                self._stream_finish(item, utt, asr)
                            else:
                                self._handle(utt, item["name"], asr)
                    if use_ptt:
                        self._holding = hold
                        # 没按 F8 就把这段音频直接丢掉：PTT 是「不按就不听」，
                        # 不能只是把 hold 置 False 又继续走能量 VAD。
                        if not hold and not item["seg"].speaking:
                            continue
                    for f in frames:
                        tick += 1
                        if streaming:
                            was = item["seg"].speaking
                            utt = item["seg"].push(f, hold=hold)
                            self._stream_tick(item, f, utt, was, asr)
                        else:
                            utt = item["seg"].push(f, hold=hold)
                            if utt is not None:
                                self._handle(utt, item["name"], asr)
                        if utt is None and tick % 5 == 0:
                            rms = float(np.sqrt(np.mean(np.square(f, dtype=np.float64)) + 1e-12))
                            db = 20 * np.log10(rms + 1e-9)
                            self.level.emit(min(1.0, max(0.0, (db + 60) / 45)))
                if not got:
                    time.sleep(0.015)
                if self._stop.is_set():
                    break
        finally:
            for item in sources_rt:
                try:
                    item["cap"].stop()
                except Exception:
                    pass
            if streaming:
                self.partial.emit("", "")
            if self._stop.is_set():
                self._set_state("idle")

    # ---------------- 流式识别 ----------------
    def _stream_lang(self, source: str) -> str:
        """这一路流式识别锁定的源语；自动语向返回空串（交给模型自动判）。"""
        src_cfg, tgt_cfg = self._direction()
        if not src_cfg or not tgt_cfg:
            return ""
        return tgt_cfg if source == "loop" else src_cfg

    def _emit_partial(self, text: str, source: str) -> None:
        # 回环开着「只翻锁定对话人」时，预览阶段还没声纹认人，先别把别人的话上屏
        if source == "loop" and self.cfg.get("voice_only_focus") and self._focus() >= 0:
            return
        self.partial.emit(text, "我" if source == "mic" else "对方")

    @staticmethod
    def _stream_reset(item: dict) -> None:
        item["stream"] = None
        item["fed"] = 0
        item["partial"] = ""
        item["partial_at"] = 0.0
        item["t0"] = 0.0

    def _stream_tick(self, item: dict, frame: np.ndarray,
                     utt: np.ndarray | None, was_speaking: bool, asr) -> None:
        """把这一帧同步喂给在线识别器，并按状态发 partial 预览或收句定稿。"""
        seg = item["seg"]
        name = item["name"]
        stream = item.get("stream")

        if utt is not None:
            # 收句（静音 / 到最长时长 / 松手）：补齐没喂过的尾巴，冲输入取终稿
            self._stream_finish(item, utt, asr)
            return
        if stream is not None and not seg.speaking:
            # 句没成（min_speech 不够被 Segmenter 丢掉）：清掉残态
            self._stream_reset(item)
            return
        if stream is None and seg.speaking:
            # 起句：新建流；把预卷和已进断句缓冲的帧一次补喂进去
            stream = asr.create_stream(self._stream_lang(name))
            item["stream"] = stream
            item["t0"] = time.perf_counter()
            buf = seg.peek()
            if buf is not None and len(buf):
                asr.feed(stream, buf)
                item["fed"] = len(buf)
            item["partial"] = ""
            item["partial_at"] = 0.0
        elif stream is not None and was_speaking:
            # 正在说：断句缓冲刚追加了这一帧，同步喂给在线识别器
            asr.feed(stream, frame)
            item["fed"] += len(frame)

        # 预览：节流 0.15s，只在文本变化时发
        if item.get("stream") is not None and seg.speaking:
            now = time.monotonic()
            if now - item["partial_at"] >= 0.15:
                text = asr.result(item["stream"])
                item["partial_at"] = now
                if text and text != item["partial"]:
                    item["partial"] = text
                    self._emit_partial(text, name)

    def _stream_finish(self, item: dict, utt: np.ndarray, asr) -> None:
        stream = item.get("stream")
        text = ""
        if stream is not None:
            tail = utt[int(item.get("fed", 0) or 0):]
            if len(tail):
                asr.feed(stream, tail)
            text = asr.finish(stream)
        t0 = float(item.get("t0") or time.perf_counter())
        self._stream_reset(item)
        self._handle_text(text, utt, item["name"], asr, t0)

    def _handle_text(self, text: str, utt: np.ndarray, source: str, asr,
                     t0: float) -> None:
        """流式定稿：识别已完成，直接走门控 → 翻译 → 上屏。"""
        text = (text or "").strip()
        if not text:
            return
        seconds = len(utt) / audio.SAMPLE_RATE
        if seconds < 0.25:
            return
        speaker, ok = self._gate(utt, source, seconds)
        if not ok:
            return
        self._set_state("working")
        try:
            self._deliver(text, "", utt, source, speaker, 0.0, t0, streamed=True)
        except Exception as exc:
            self.error.emit(f"语音处理失败：{type(exc).__name__}: {exc}")
        finally:
            if not self._stop.is_set():
                self._set_state("listening")

    # ---------------- 整句识别 ----------------
    def _gate(self, utt: np.ndarray, source: str, seconds: float) -> tuple[str, bool]:
        """回环：先挡音效、再认人，最后才花时间做识别。
        顺序很要紧：被锁掉的说话人不该占 ASR 的时间。"""
        speaker = "我" if source == "mic" else "对方"
        if source == "loop":
            if not audio.speech_like(utt):
                # 游戏里音效连绵不断，这条提示要限流，不能刷屏
                now = time.monotonic()
                if now - self._last_skip > 6.0:
                    self._last_skip = now
                    self.notice.emit("回环里这段不像人声（音效或音乐），已跳过")
                return speaker, False
            idx, speaker = self._identify(utt)
            focus = self._focus()
            if self.cfg.get("voice_only_focus") and focus >= 0 and idx != focus:
                self.heard.emit(speaker, f"{seconds:.1f}s 语音，不是对话人，未翻译")
                return speaker, False
        return speaker, True

    def _handle(self, utt: np.ndarray, source: str, asr: AsrEngine) -> None:
        seconds = len(utt) / audio.SAMPLE_RATE
        if seconds < 0.25:
            return
        speaker, ok = self._gate(utt, source, seconds)
        if not ok:
            return
        src_cfg, _ = self._direction()
        self._set_state("working")
        try:
            t0 = time.perf_counter()
            res = asr.transcribe(utt, language=src_cfg or None)
            text = res.get("text", "").strip()
            if not text:
                return
            self._deliver(text, res.get("lang") or "", utt, source, speaker,
                          float(res.get("ms", 0) or 0), t0)
        except Exception as exc:
            self.error.emit(f"语音处理失败：{type(exc).__name__}: {exc}")
        finally:
            if not self._stop.is_set():
                self._set_state("listening")

    def _deliver(self, text: str, lang: str, utt: np.ndarray, source: str,
                 speaker: str, asr_ms: float, t0: float,
                 streamed: bool = False) -> None:
        seconds = len(utt) / audio.SAMPLE_RATE
        src_cfg, tgt_cfg = self._direction()
        if source == "loop" and src_cfg and tgt_cfg:
            src_cfg, tgt_cfg = tgt_cfg, src_cfg   # 队友说的是反方向
        src = src_cfg or lang or detect(text) or "zh"
        tgt = tgt_cfg or auto_target(src)

        t1 = time.perf_counter()
        out, engine = self._translate(text, src, tgt)
        mt_ms = (time.perf_counter() - t1) * 1000

        if not out:
            self.error.emit(
                f"没有可用的 {pair_label(src, tgt)} 翻译模型：到「模型」页下载"
                " Hy-MT3（102 语种，推荐）或 NLLB（200 语向），或对应语向的 OPUS-MT。")
            out = text

        asr_part = "识别 流式" if streamed else f"识别 {asr_ms:.0f}ms"
        info = (f"{asr_part} · 翻译 {mt_ms:.0f}ms · {engine}"
                f" · {seconds:.1f}s 音频 / 共 {time.perf_counter() - t0:.1f}s")
        self.result.emit(text, out, info, speaker)

        # 只把我自己说的话打出去。队友的话打进聊天框等于替对面发言。
        if source == "mic" and self.cfg.get("voice_type_out") and out and out != text:
            self._type_out(out)

    # ---------------- 翻译 ----------------
    def _translate(self, text: str, src: str, tgt: str) -> tuple[str, str]:
        eng, name = self._engine_for(src, tgt)
        out = ""
        if eng is not None:
            try:
                if _accepts_source(eng):
                    got = eng.translate([text], tgt, source=src)
                else:
                    got = eng.translate([text], tgt)
                out = (got[0] if got else "").strip()
            except Exception as exc:
                self.error.emit(f"翻译失败：{exc}")

        if (not out or out == text or self._bad(text, out, tgt)):
            svc = self._service_provider()
            if svc is not None:
                try:
                    alt = svc.translate([text], tgt)[0].strip()
                except Exception:
                    alt = ""
                if alt and alt != text and not self._bad(text, alt, tgt):
                    return alt, "词表/缓存"
        return out, name

    @staticmethod
    def _bad(src: str, out: str, tgt: str) -> bool:
        if degenerate(src, out, tgt):
            return True
        # 目标英文却整段是汉字：模型没生效（拿中→中模型硬翻的典型症状）
        if tgt.startswith("en") and detect(out) == "zh":
            return True
        return False

    def _engine_for(self, src: str, tgt: str):
        shared = self._engine_provider()
        if shared is not None and self._capable(shared, src, tgt):
            return shared, getattr(shared, "name", "共享引擎")

        svc = self._service_provider()
        dedicated = [m for m in for_pair(src, tgt)
                     if m.installed and not m.builtin
                     and m.runtime != "llama_server"
                     and m.src != "*" and m.tgt != "*"]
        # 没有专用双语小模型时只能上多语大模型。让它挂在共享翻译服务里：
        # 屏幕链路和语音各起一份 NLLB 会多吃 900MB 内存，而且加载两次。
        if svc is not None and not dedicated and getattr(svc, "multi", None) is None:
            try:
                svc.warm_multi()
            except Exception:
                pass
        if svc is not None:
            m = getattr(svc, "multi", None)
            if m is not None and self._capable(m, src, tgt):
                return m, getattr(m, "name", "多语引擎")

        spec = by_id(self.cfg.get("voice_nmt_model") or "")
        if spec is None or not spec.installed or spec.kind != "nmt":
            avail = [m for m in for_pair(src, tgt) if m.installed and not m.builtin]
            # ONNX 小模型优先：llama-server 再起一个实例要吃 1GB+
            avail.sort(key=lambda m: (m.runtime == "llama_server", -m.speed, -m.quality))
            spec = avail[0] if avail else None
        if spec is None:
            return None, "无模型"

        with self._lock:
            eng = self._engines.get(spec.id)
            if eng is None:
                eng = load_local(spec)
                # 双向各留一份：说一句自己、听一句队友就来回换引擎太浪费
                if len(self._engines) >= 3:
                    old_id, old = next(iter(self._engines.items()))
                    if hasattr(old, "close"):
                        try:
                            old.close()
                        except Exception:
                            pass
                    self._engines.pop(old_id, None)
                self._engines[spec.id] = eng
            return eng, spec.name

    @staticmethod
    def _capable(eng, src: str, tgt: str) -> bool:
        spec = getattr(eng, "spec", None)
        if spec is None or getattr(spec, "kind", "") != "nmt":
            return False
        if spec.src not in (src, "*") or spec.tgt not in (tgt, "*"):
            return False
        if getattr(eng, "is_nllb", False):
            from .models.nmt_onnx import NLLB_LANG
            return src in NLLB_LANG and tgt in NLLB_LANG
        return True

    # ---------------- 键盘输出 ----------------
    def _type_out(self, text: str) -> None:
        hwnd = None
        raw = self.cfg.get("voice_type_window")
        if raw not in (None, ""):
            try:
                hwnd = int(raw)
            except (TypeError, ValueError):
                hwnd = None
        expect_pid = None
        raw_pid = self.cfg.get("voice_type_window_pid")
        if raw_pid not in (None, ""):
            try:
                expect_pid = int(raw_pid)
            except (TypeError, ValueError):
                expect_pid = None
        mode = self.cfg.get("voice_type_mode", "type")
        enter = bool(self.cfg.get("voice_type_enter", True))
        # 打字间隔：快=2ms，稳=8ms。游戏输入框对同帧连发敏感，默认稳。
        delay = 0.002 if self.cfg.get("voice_type_speed") == "fast" else 0.008
        ok, msg = typer.deliver(text, mode=mode, enter=enter, hwnd=hwnd, delay=delay,
                                expect_pid=expect_pid)
        if not ok:
            self.error.emit(f"键盘输出失败：{msg}")
