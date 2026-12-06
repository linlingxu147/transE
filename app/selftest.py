"""自测：逐段验证抓帧 / 差分 / OCR / 翻译 / 文档模型。不启动 GUI。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def _hr(title: str) -> None:
    print(f"\n{'=' * 62}\n{title}\n{'=' * 62}")


def main() -> int:
    DATA.mkdir(exist_ok=True)
    from . import win32

    win32.set_dpi_awareness()
    ok = True

    # 1. 窗口枚举
    _hr("[1] 窗口枚举")
    try:
        wins = win32.list_windows()
        print(f"找到 {len(wins)} 个可捕获窗口")
        for w in wins[:6]:
            print(f"  · {w.label}")
        if not wins:
            print("  ! 没有窗口，后续实时测试跳过")
    except Exception as exc:
        ok = False
        print(f"  ✗ 失败：{exc}")

    # 2. 抓帧
    _hr("[2] 屏幕抓帧（BitBlt + DIB）")
    try:
        sw = win32.user32.GetSystemMetrics(0)
        sh = win32.user32.GetSystemMetrics(1)
        print(f"主屏分辨率：{sw}×{sh}")
        cap = win32.ScreenCapturer(sw, sh)
        t0 = time.perf_counter()
        frame = cap.grab(0, 0)
        dt = (time.perf_counter() - t0) * 1000
        print(f"首帧 {dt:.1f}ms   shape={frame.shape}")
        times = []
        for _ in range(10):
            t = time.perf_counter()
            frame = cap.grab(0, 0)
            times.append((time.perf_counter() - t) * 1000)
        print(f"连续 10 帧：均值 {np.mean(times):.1f}ms  最小 {min(times):.1f}ms")
        cv2.imwrite(str(DATA / "selftest_screen.png"), frame[:, :, :3])
        print(f"已保存 {DATA / 'selftest_screen.png'}")
    except Exception as exc:
        ok = False
        print(f"  ✗ 失败：{exc}")
        return 1

    # 3. 差分
    _hr("[3] 分块差分")
    try:
        from .vision import TileDiffer
        d = TileDiffer()
        full = d.compute(frame)
        print(f"首帧全量 ROI：{full}")
        empty = d.compute(frame)
        print(f"同一帧再来一次：{empty}  (期望 [])")
        mutated = frame.copy()
        cv2.rectangle(mutated, (300, 300), (900, 380), (255, 255, 255), -1)
        cv2.putText(mutated, "Hello World", (320, 365),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.8, (0, 0, 0), 4)
        rois = d.compute(mutated)
        print(f"改动一块后 ROI：{rois}")
        print(f"差分耗时：{d.last_cost_ms:.2f}ms")
        if not rois:
            ok = False
            print("  ✗ 未检出变化")
    except Exception as exc:
        ok = False
        print(f"  ✗ 失败：{exc}")

    # 4. OCR（合成图 + 真实截图）
    _hr("[4] OCR")
    try:
        from .ocr import OcrEngine
        from .vision import group_lines, should_translate

        img = np.full((240, 900, 3), 250, np.uint8)
        cv2.putText(img, "Open Settings", (30, 70),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (20, 20, 20), 3, cv2.LINE_AA)
        cv2.putText(img, "Graphics Quality: High", (30, 140),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.2, (20, 20, 20), 3, cv2.LINE_AA)
        cv2.putText(img, "Press any key to continue", (30, 210),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.1, (20, 20, 20), 3, cv2.LINE_AA)
        cv2.imwrite(str(DATA / "selftest_synth.png"), img)

        t0 = time.perf_counter()
        engine = OcrEngine()
        print(f"引擎初始化 {(time.perf_counter() - t0) * 1000:.0f}ms")

        t0 = time.perf_counter()
        blocks = group_lines(engine.run(img))
        dt = (time.perf_counter() - t0) * 1000
        print(f"合成图识别 {len(blocks)} 行，耗时 {dt:.0f}ms")
        for b in blocks:
            print(f"  · {b.text!r}  rect={b.rect}  score={b.score:.3f}")
            print(f"    需翻译={should_translate(b.text)}")
        if len(blocks) < 3:
            ok = False
            print("  ✗ 合成图行数不足")
    except Exception as exc:
        ok = False
        print(f"  ✗ 失败：{exc}")
        return 1

    # 5. 翻译 + 缓存
    _hr("[5] 翻译与缓存")
    try:
        from .translate import DictTranslator, TranslateService, TranslationCache
        cache = TranslationCache(DATA / "selftest_cache.db")
        svc = TranslateService(cache, primary=None)
        src = ["Open Settings", "Graphics Quality: High", "Press any key to continue",
               "Totally unknown sentence here", "Open Settings"]
        t0 = time.perf_counter()
        out1 = svc.translate(src, "zh")
        dt1 = (time.perf_counter() - t0) * 1000
        print(f"首次翻译 {dt1:.1f}ms 引擎={svc.last_engine}")
        for s, t in zip(src, out1):
            print(f"  {s!r}  →  {t!r}")
        t0 = time.perf_counter()
        out2 = svc.translate(src, "zh")
        dt2 = (time.perf_counter() - t0) * 1000
        print(f"再次翻译 {dt2:.3f}ms 引擎={svc.last_engine} 命中率={cache.hit_rate:.0%}")
        if dt2 > dt1:
            ok = False
            print("  ✗ 缓存未生效")
    except Exception as exc:
        ok = False
        print(f"  ✗ 失败：{exc}")

    # 6. 文档模型
    _hr("[6] ScreenDoc 区域模型")
    try:
        from .store import RegionStore
        from .vision import TextBlock
        st = RegionStore()
        blocks = [TextBlock(rect=(100, 100, 160, 24), text="Open Settings", score=0.98)]
        p1 = st.replace_rect((80, 80, 400, 100), blocks, frame)
        print(f"首次：新增 {len(p1)} 个待翻译区域，库存 {len(st)}")
        st.apply_translation(p1[0].rid, p1[0].rev, "打开设置")
        p2 = st.replace_rect((80, 80, 400, 100), blocks, frame)
        print(f"同样内容再来一次：待翻译 {len(p2)}  (期望 0，译文保留)")
        if p2:
            ok = False
            print("  ✗ 未命中复用")
        blocks2 = [TextBlock(rect=(100, 100, 160, 24), text="Save Game", score=0.97)]
        p3 = st.replace_rect((80, 80, 400, 100), blocks2, frame)
        print(f"文字变了：待翻译 {len(p3)}，库存 {len(st)}，旧译文已清空="
              f"{st.snapshot()[0].tgt == ''}")
        stale = st.apply_translation(p1[0].rid, 0, "过期结果")
        print(f"过期 rev 写入被丢弃：{stale is None}")
    except Exception as exc:
        ok = False
        print(f"  ✗ 失败：{exc}")

    _hr("结果")
    print("全部通过 ✓" if ok else "存在失败项 ✗")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
