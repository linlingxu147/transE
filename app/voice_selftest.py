"""语音链路自检：不开主界面，分段验证断句 / 识别 / 翻译 / 键盘注入。

用法：
  python -m app.voice_selftest                  # 用 data/voice_test 的样例跑全链
  python -m app.voice_selftest --wav a.wav --to en
  python -m app.voice_selftest --devices        # 列麦克风
  python -m app.voice_selftest --type-test      # 自建输入框验证 SendInput

退出码非 0 表示有环节没过，便于改完直接看结果。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "voice_test"


def _decode(path: Path) -> np.ndarray:
    from faster_whisper.audio import decode_audio
    return decode_audio(str(path), sampling_rate=16000)


def _segments(wav: np.ndarray, sensitivity: str = "normal") -> list[np.ndarray]:
    from .audio import FRAME, Segmenter
    seg = Segmenter(sensitivity=sensitivity)
    out: list[np.ndarray] = []
    for i in range(0, len(wav) - FRAME + 1, FRAME):
        got = seg.push(wav[i:i + FRAME])
        if got is not None:
            out.append(got)
    tail = seg.flush()
    if tail is not None:
        out.append(tail)
    return out


def _translate(text: str, tgt: str) -> tuple[str, str]:
    from .models import for_pair, load_local
    avail = [m for m in for_pair("zh" if tgt == "en" else "en", tgt)
             if m.installed and not m.builtin]
    if not avail:
        from .translate import DictTranslator
        return DictTranslator().translate([text], tgt)[0], "dict"
    avail.sort(key=lambda m: (m.runtime == "llama_server", -m.speed, -m.quality))
    spec = avail[0]
    eng = load_local(spec)
    return eng.translate([text], tgt, source="zh" if tgt == "en" else "en")[0], spec.id


def run_wav(path: Path, model: str, device: str, tgt: str) -> bool:
    from .asr import load_asr

    print(f"\n== {path.name} ==")
    wav = _decode(path)
    print(f"音频 {len(wav)/16000:.2f}s / 16kHz")

    segs = _segments(wav)
    print(f"断句 {len(segs)} 段：" + "、".join(f"{len(s)/16000:.2f}s" for s in segs))
    if not segs:
        print("断句失败：VAD 一段都没切出来")
        return False

    asr = load_asr(model, device=device)
    print(f"模型 {model} · {asr.backend}")
    texts = []
    for i, s in enumerate(segs):
        r = asr.transcribe(s, language=None)
        texts.append(r["text"])
        print(f"  [{i}] {r['text']}  ({r['lang']} {r['prob']:.2f}, {r['ms']:.0f}ms)")
    src = " ".join(t for t in texts if t).strip()
    if not src:
        print("识别为空")
        return False

    out, engine = _translate(src, tgt)
    print(f"译文（{engine}） {out}")
    return bool(out and out != src)


def type_test(text: str = "Hello 123, transE.") -> bool:
    from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

    from . import typer

    app = QApplication.instance() or QApplication(sys.argv[:1])
    win = QWidget()
    win.setWindowTitle("transE 键盘注入自检")
    lay = QVBoxLayout(win)
    edit = QLineEdit()
    lay.addWidget(edit)
    win.resize(420, 80)
    win.show()
    win.raise_()
    win.activateWindow()
    edit.setFocus()
    for _ in range(15):
        app.processEvents()
        time.sleep(0.02)

    ok, msg = typer.deliver(text, hwnd=int(win.winId()), allow_self=True)
    for _ in range(40):
        app.processEvents()
        time.sleep(0.02)
    got = edit.text()
    print(f"SendInput {ok}  期望 {text!r}  实际 {got!r}  {msg}")
    win.close()
    return got == text


def speaker_test(model_id: str = "campplus-zh-en") -> bool:
    """声纹自检：同人相似度要高、异人相似度要低，聚类要能分成两个人。"""
    from .models import by_id
    from .speaker import SpeakerBook, SpeakerEmbedder, kaldi_fbank

    spec = by_id(model_id)
    if spec is None or not spec.installed:
        print(f"缺少声纹模型 {model_id}：到「模型」页下载 CAM++ 说话人识别（28 MB）")
        return False
    emb = SpeakerEmbedder(spec.dir / "campplus.onnx")

    zh = _decode(DATA / "zh.wav")
    en = _decode(DATA / "en.wav")
    print("\n== 声纹 ==")
    print(f"fbank {kaldi_fbank(zh).shape}（应为 (T, 80)）")
    t0 = time.perf_counter()
    ez, ee = emb.embed(zh), emb.embed(en)
    print(f"嵌入 {ez.size} 维，单句 {(time.perf_counter()-t0)*1000/2:.0f} ms")

    n = len(zh) // 2
    same = float(np.dot(emb.embed(zh[:n]), emb.embed(zh[n:])))
    cross = float(np.dot(ez, ee))
    print(f"同人（中文前后半）相似度 {same:.3f}   异人（中/英）{cross:.3f}")

    book = SpeakerBook()
    order = []
    for clip, name in ((zh[:n], "zh-a"), (en[:len(en)//2], "en-a"),
                       (zh[n:], "zh-b"), (en[len(en)//2:], "en-b")):
        idx = book.add(emb.embed(clip))
        order.append((name, idx))
        print(f"  {name} → 说话人 {idx + 1}")
    ids = {name: idx for name, idx in order}
    ok = ids["zh-a"] == ids["zh-b"] and ids["en-a"] == ids["en-b"] and ids["zh-a"] != ids["en-a"]
    print("聚类", "正确：两个人、各两句" if ok else f"错误：{order}")
    return ok and same > 0.6 and cross < 0.5


def _fake_capture(blocks: list[np.ndarray]):
    """假的采集设备：按块吐音频，吐完继续吐静音（真实设备就是这样）。"""

    class Fake:
        def __init__(self, *a, **k):
            self.q = list(blocks)
            self.dropped = 0
            self.rate = 16000
            Fake.last = self

        def start(self):
            pass

        def drain(self, max_frames: int = 48):
            out, self.q = self.q[:max_frames], self.q[max_frames:]
            if len(out) < max_frames:
                out = out + [np.zeros(480, dtype=np.float32)] * 2
            time.sleep(0.03)
            return out

        def read(self, max_frames=8, timeout=0.1):
            return self.drain(max_frames)

        def stop(self):
            pass

    return Fake


def fake_run(wav: Path, direction: str, model: str, device: str,
             source: str = "mic", type_out: bool = False) -> bool:
    """用 WAV 冒充采集设备，跑完整 VoiceService（预载 → 断句 → 识别 → 翻译）。"""
    from PySide6.QtCore import QCoreApplication

    from . import audio
    from .translate import TranslationCache, TranslateService
    from .voice import VoiceService

    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    pcm = _decode(wav)
    blocks = [pcm[i:i + 480] for i in range(0, len(pcm) - 480 + 1, 480)]

    Fake = _fake_capture(blocks)
    if source == "loop":
        audio.LoopbackCapture = Fake
    else:
        audio.MicCapture = Fake
    cache = DATA / "tmp_cache.db"
    svc = TranslateService(TranslationCache(str(cache)))
    cfg = {"voice_asr_model": model, "voice_device": device, "voice_direction": direction,
           "voice_sensitivity": "normal", "voice_mic": "", "voice_ptt": False,
           "voice_source": source, "voice_loop_device": "", "voice_speaker": True,
           "voice_only_focus": False, "voice_focus": -1,
           "voice_type_out": type_out, "voice_type_mode": "type", "voice_type_speed": "stable",
           "voice_type_enter": True, "voice_type_window": ""}
    voice = VoiceService(cfg, lambda: None, lambda: svc)
    got: list[tuple[str, str, str, str]] = []
    voice.result.connect(lambda s, t, i, spk: got.append((s, t, i, spk)))
    voice.notice.connect(lambda t: print(f"  提示 {t}") if t else None)

    t0 = time.time()
    drained_at: float | None = None   # 音频喂完/上一条结果之后的静默起点
    seen = 0
    voice.start()
    while time.time() - t0 < 150:
        app.processEvents()
        if len(got) != seen:  # 只有新结果才刷新静默计时
            seen = len(got)
            drained_at = time.time()
        # 静默计时必须从「预热结束、采集真正开始拉数据之后」算起：
        # voice.start() 是异步的，中文单段样例只有 5.6s，预热耗时如果算进
        # 静默里，音频刚喂完就会立刻 break，定稿还没出就收工（误报 0 条）。
        cap = getattr(Fake, "last", None)
        if cap is not None and drained_at is None and not cap.q:
            drained_at = time.time()
        # 音频喂完且安静 5 秒就收工，不必等满超时
        if drained_at is not None and voice.state_name != "working" \
                and time.time() - drained_at > 5:
            break
        time.sleep(0.05)
    voice.stop()
    for s, t, info, spk in got:
        print(f"  [{spk}] {s}\n  → {t}\n  ({info})")
    print(f"  {source}/{direction} 共 {len(got)} 条，用时 {time.time() - t0:.1f}s")
    return bool(got)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav")
    ap.add_argument("--model", default="whisper-small")
    ap.add_argument("--device", default="cpu", choices=["cpu", "cuda"])
    ap.add_argument("--to", default="en", choices=["en", "zh"])
    ap.add_argument("--devices", action="store_true")
    ap.add_argument("--type-test", action="store_true")
    ap.add_argument("--fake-mic", action="store_true",
                    help="用样例 WAV 冒充麦克风，跑完整 VoiceService")
    ap.add_argument("--fake-loop", action="store_true",
                    help="用样例 WAV 冒充系统回环，验证队友语音链路与说话人")
    ap.add_argument("--spk-test", action="store_true", help="声纹相似度与聚类自检")
    args = ap.parse_args()

    from .audio import list_input_devices

    if args.devices:
        devs = list_input_devices()
        print("录音设备：")
        for i, name in devs:
            print(f"  [{i}] {name}")
        if not devs:
            print("  （无）")
        return 0

    if args.type_test:
        return 0 if type_test() else 1

    if args.spk_test:
        return 0 if speaker_test() else 1

    if args.fake_mic:
        zh = DATA / "zh.wav"
        en = DATA / "en.wav"
        ok = True
        if zh.is_file():
            print("\n== 中文语音 → 英文 ==")
            ok = fake_run(zh, "zh2en", args.model, args.device) and ok
        if en.is_file():
            print("\n== 英文语音 → 中文 ==")
            ok = fake_run(en, "en2zh", args.model, args.device) and ok
        print("\n结论：", "通过" if ok else "有环节未通过")
        return 0 if ok else 1

    if args.fake_loop:
        en = DATA / "en.wav"
        if not en.is_file():
            print(f"缺少样例 {en}")
            return 1
        print("\n== 系统声音（队友英文）→ 中文，带说话人 ==")
        ok = fake_run(en, "zh2en", args.model, args.device, source="loop")
        print("\n结论：", "通过" if ok else "有环节未通过")
        return 0 if ok else 1

    if args.wav:
        return 0 if run_wav(Path(args.wav), args.model, args.device, args.to) else 1

    zh = DATA / "zh.wav"
    en = DATA / "en.wav"
    ok = True
    if zh.is_file():
        ok = run_wav(zh, args.model, args.device, "en") and ok
    else:
        print(f"缺少样例 {zh}")
    if en.is_file():
        ok = run_wav(en, args.model, args.device, "zh") and ok
    else:
        print(f"缺少样例 {en}")
    print("\n结论：", "通过" if ok else "有环节未通过")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())