"""端到端离线验证：抓帧/合成图 → 差分 → OCR → 翻译 → 合成覆盖效果。

不弹任何窗口，最后输出两张图：
  data/e2e_original.png  原始画面
  data/e2e_result.png    覆盖译文后的画面
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

# 用真实 platforms 插件（不强制 offscreen），否则拿不到系统中文字体，
# 绘制出来全是方框。QImage 离屏绘制不需要显示窗口。
import cv2
import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def make_mockup() -> np.ndarray:
    """画一个英文设置界面，模拟游戏/软件 UI。"""
    w, h = 960, 560
    img = np.full((h, w, 3), 28, np.uint8)
    cv2.rectangle(img, (0, 0), (w, 64), (44, 44, 48), -1)
    cv2.putText(img, "SETTINGS", (28, 44), cv2.FONT_HERSHEY_DUPLEX, 1.1, (235, 235, 235), 2, cv2.LINE_AA)

    rows = [
        ("Graphics Quality", "High"),
        ("Shadow Quality", "Medium"),
        ("Anti-Aliasing", "Enabled"),
        ("Field of View", "90"),
        ("Master Volume", "80"),
    ]
    y = 130
    for label, value in rows:
        cv2.putText(img, label, (40, y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (225, 225, 225), 2, cv2.LINE_AA)
        cv2.putText(img, value, (620, y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (120, 200, 255), 2, cv2.LINE_AA)
        cv2.line(img, (40, y + 26), (920, y + 26), (70, 70, 76), 1)
        y += 74

    cv2.rectangle(img, (40, 470), (250, 520), (60, 60, 66), -1)
    cv2.putText(img, "Back", (110, 502), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (230, 230, 230), 2, cv2.LINE_AA)
    cv2.rectangle(img, (710, 470), (920, 520), (70, 120, 210), -1)
    cv2.putText(img, "Apply Changes", (730, 502), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
    return img


def grab_window(index: int | None) -> tuple[np.ndarray, str]:
    from . import win32
    if index is None:
        return make_mockup(), "synthetic"
    wins = win32.list_windows()
    if not wins:
        raise SystemExit("没有可捕获的窗口")
    info = wins[index]
    cap = win32.ScreenCapturer(info.rect[2], info.rect[3])
    try:
        frame = cap.grab(info.rect[0], info.rect[1])
    finally:
        cap.close()
    return frame[:, :, :3], info.label


def main() -> int:
    DATA.mkdir(exist_ok=True)
    app = QGuiApplication.instance() or QGuiApplication([])

    idx = None
    for a in sys.argv[1:]:
        if a.startswith("--window="):
            idx = int(a.split("=", 1)[1])

    frame_bgr, title = grab_window(idx)
    print(f"画面来源：{title}   尺寸 {frame_bgr.shape[1]}×{frame_bgr.shape[0]}")
    frame_bgra = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2BGRA)

    from .ocr import OcrEngine
    from .overlay import OverlayItem, bgra_to_qimage, paint_items
    from .store import RegionStore
    from .translate import TranslationCache, TranslateService
    from .vision import TileDiffer, group_lines, merge_paragraphs, should_translate

    # 1. 差分
    differ = TileDiffer()
    t = time.perf_counter()
    rois = differ.compute(frame_bgra)
    print(f"\n[感知] 差分 {differ.last_cost_ms:.2f}ms  ROI {len(rois)} 个")

    # 2. OCR
    engine = OcrEngine()
    t = time.perf_counter()
    blocks = []
    for rect in rois:
        x, y, w, h = rect
        crop = np.ascontiguousarray(frame_bgr[y:y + h, x:x + w])
        found = engine.run(crop, offset=(x, y))
        blocks.extend(found)
    ocr_ms = (time.perf_counter() - t) * 1000
    print(f"[理解] OCR {ocr_ms:.0f}ms，原始块 {len(blocks)} 个  (引擎内部 {engine.last_ms:.0f}ms)")

    lines = merge_paragraphs(group_lines(blocks))
    kept = [b for b in lines if should_translate(b.text, "zh")]
    print(f"[理解] 合成 {len(lines)} 行，过滤后 {len(kept)} 行待翻译")
    for b in kept:
        print(f"       · {b.text!r}  {b.rect}  {b.score:.2f}")

    # 3. 文档 + 翻译
    store = RegionStore()
    pending = store.replace_rect((0, 0, frame_bgr.shape[1], frame_bgr.shape[0]), kept, frame_bgra)
    cache = TranslationCache(DATA / "e2e_cache.db")
    primary = None
    model_id = None
    for a in sys.argv[1:]:
        if a.startswith("--model="):
            model_id = a.split("=", 1)[1]
    if model_id:
        from .models import by_id, load_local
        spec = by_id(model_id)
        if spec is None or not spec.installed:
            raise SystemExit(f"模型不可用：{model_id}")
        t = time.perf_counter()
        primary = load_local(spec)
        print(f"[引擎] 本地 {spec.name} 加载 {(time.perf_counter()-t)*1000:.0f}ms")
    svc = TranslateService(cache, primary=primary)
    t = time.perf_counter()
    texts = [r.src for r in pending]
    outs = svc.translate(texts, "zh")
    tx_ms = (time.perf_counter() - t) * 1000
    for r, out in zip(pending, outs):
        store.apply_translation(r.rid, r.rev, out)
    print(f"[表达] 翻译 {tx_ms:.1f}ms 引擎={svc.last_engine}")

    regions = [r for r in store.snapshot() if r.tgt]
    print(f"[表达] 完成 {len(regions)} 个区域")
    for r in regions:
        print(f"       {r.src!r} → {r.tgt!r}")

    # 4. 合成
    items: list[OverlayItem] = []
    for r in regions:
        items.append(OverlayItem(
            rid=r.rid, rect=r.rect, text=r.tgt,
            fg=r.fg, bg=r.bg, rev=r.rev, patch=bgra_to_qimage(r.patch),
        ))

    h, w = frame_bgra.shape[:2]
    qimg = QImage(frame_bgra.data, w, h, 4 * w, QImage.Format_ARGB32).copy()
    painter = QPainter(qimg)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    paint_items(painter, items, QRectF(0, 0, w, h))
    painter.end()

    src_path = DATA / "e2e_original.png"
    out_path = DATA / "e2e_result.png"
    cv2.imwrite(str(src_path), frame_bgr)
    qimg.save(str(out_path))

    # 拼一张对比图
    left = frame_bgr.copy()
    qimg2 = qimg.convertToFormat(QImage.Format_ARGB32)
    raw = np.frombuffer(qimg2.constBits(), np.uint8).reshape(h, qimg2.bytesPerLine())
    right = raw[:, : w * 4].reshape(h, w, 4)[:, :, :3].copy()
    divider = np.full((h, 4, 3), 200, np.uint8)
    combo = np.hstack([left, divider, right])
    cv2.imwrite(str(DATA / "e2e_compare.png"), combo)

    print(f"\n已输出：\n  {src_path}\n  {out_path}\n  {DATA / 'e2e_compare.png'}")
    print(f"\n[汇总] 差分 {differ.last_cost_ms:.1f}ms + OCR {ocr_ms:.0f}ms + 翻译 {tx_ms:.1f}ms "
          f"= 首帧 {(differ.last_cost_ms + ocr_ms + tx_ms):.0f}ms（不含模型预热）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
