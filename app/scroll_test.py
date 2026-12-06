"""滚动场景回归：运动补偿 / 停稳清理 / 覆盖层脏区。不依赖真实屏幕。

合成一页多行英文，模拟向上滚动，验证：
  1. MotionTracker 能检出整帧位移（滚动），且静止/局部变化不误报；
  2. shift_all 让译文区域随内容平移、滚出画面的区域撤下；
  3. 停稳全帧重读(full_frame=True)立即清掉消失区域，不留幽灵；
  4. Overlay.set_items 的脏区同时覆盖移动前的旧位置与底衬外扩范围。
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np

LINES = [
    "In this release we open sourced TransRubric.",
    "It outperforms other systems on WMT26 metrics.",
    "We also welcome you to try HyTranslate extension.",
    "Scan the QR code below to download the app.",
    "Supported languages include English and Japanese.",
]
W, H = 1280, 720


def make_page(offset: int) -> np.ndarray:
    img = np.full((H, W, 3), 250, np.uint8)
    for i, t in enumerate(LINES):
        y = 120 + i * 90 - offset
        if -40 < y < H + 40:
            cv2.putText(img, t, (60, y), cv2.FONT_HERSHEY_SIMPLEX,
                        1.0, (20, 20, 20), 2, cv2.LINE_AA)
    return cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)


def blocks_at(offset: int) -> list:
    from .vision import TextBlock
    out = []
    for i, t in enumerate(LINES):
        y = 120 + i * 90 - offset
        if 0 <= y <= H - 30:
            out.append(TextBlock(rect=(60, y - 24, 700, 30), text=t, score=0.98))
    return out


def main() -> int:
    ok = True

    def check(cond: bool, msg: str) -> None:
        nonlocal ok
        print(("  ✓ " if cond else "  ✗ ") + msg)
        if not cond:
            ok = False

    print("[1] MotionTracker 位移检测")
    from .vision import MotionTracker
    mt = MotionTracker()
    check(mt.update(make_page(0)) is None, "首帧无位移")
    check(mt.update(make_page(0)) is None, "静止帧不误报")
    shift = mt.update(make_page(30))
    check(shift is not None and abs(shift[1] + 30) <= 2 and abs(shift[0]) <= 2,
          f"向上滚 30px 检出位移 {shift}")
    # 局部变化（只改一小块）不应判为全局滚动
    local = make_page(30).copy()
    cv2.rectangle(local, (900, 500), (1000, 560), (0, 0, 255), -1)
    check(mt.update(local) is None, "局部色块变化不误报为滚动")

    print("[2] shift_all 平移与出界撤下")
    from .store import RegionStore
    st = RegionStore()
    frame = make_page(0)
    pending = st.replace_rect((0, 0, W, H), blocks_at(0), frame, full_frame=True)
    for r in pending:
        st.apply_translation(r.rid, r.rev, "译文" + str(r.rid))
    n0 = len(st)
    y_before = {r.rid: r.rect[1] for r in st.snapshot()}
    changed = st.shift_all(0, -30, (W, H))
    check(changed and all(r.rect[1] == y_before[r.rid] - 30 for r in st.snapshot()),
          "区域随内容上移 30px")
    check(all(r.tgt for r in st.snapshot()), "平移保留译文（不重翻）")
    st.shift_all(0, -400, (W, H))
    check(len(st) < n0, "滚出画面的区域被撤下")

    print("[3] 停稳全帧重读立即清理幽灵")
    st2 = RegionStore()
    p = st2.replace_rect((0, 0, W, H), blocks_at(0), frame, full_frame=True)
    for r in p:
        st2.apply_translation(r.rid, r.rev, "译文")
    gone = blocks_at(0)[1:]   # 第一行消失
    st2.replace_rect((0, 0, W, H), gone, frame, full_frame=False)
    check(len(st2) == len(p), "非全帧：宽限保留（防闪烁）")
    st2.replace_rect((0, 0, W, H), gone, frame, full_frame=True)
    check(len(st2) == len(gone), "全帧重读：消失区域立即撤下，无幽灵")

    print("[4] Overlay 脏区覆盖旧位置与底衬外扩")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QRect, QPoint
    app = QApplication.instance() or QApplication(sys.argv)
    from .overlay import Overlay, OverlayItem, cover_of
    ov = Overlay()
    ov.resize(W, H)
    calls = []
    orig = ov.update

    def spy(*a):
        calls.append(a[0] if a else None)
        return orig(*a)

    ov.update = spy
    tall = OverlayItem(rid=1, rect=(100, 300, 600, 200), text="段落译文",
                       fg=(20, 20, 20), bg=(250, 250, 250), rev=1)
    ov.set_items([tall])
    calls.clear()
    moved = OverlayItem(rid=1, rect=(100, 260, 600, 200), text="段落译文",
                        fg=(20, 20, 20), bg=(250, 250, 250), rev=1)
    ov.set_items([moved])
    check(len(calls) == 1, "移动触发一次重绘")
    d = calls[0]
    if d is None:
        check(True, "整窗重绘（覆盖旧位置）")
    else:
        check(d.contains(QPoint(150, 320)) and d.contains(QPoint(150, 280)),
              "脏区同时含旧位置与新位置")
        check(d.height() >= cover_of(tall.rect).height(),
              "脏区高度不小于底衬外扩（多行段落不被裁切）")
    ov.close()

    print("[5] 流水线集成：滚动跟随 → 停稳重读无幽灵")
    import time
    import app.pipeline as P
    import app.ocr as O
    from .translate import TranslateService, TranslationCache
    cur = {"off": 0}

    class FakeCap:
        def __init__(self, w, h, hwnd=None):
            self.width, self.height = w, h

        def grab(self, x, y):
            return make_page(cur["off"])

        def close(self):
            pass

    class FakeOcr:
        def __init__(self, *a, **k):
            pass

        def run(self, img, offset=(0, 0)):
            return blocks_at(cur["off"])

    old_cap, old_rect, old_ocr = P.ScreenCapturer, P.get_window_rect, O.OcrEngine
    old_p_ocr = P.OcrEngine   # pipeline 顶部已绑定名字，需一并 patch
    P.ScreenCapturer, P.get_window_rect, O.OcrEngine = (
        FakeCap, lambda hwnd: (0, 0, W, H), FakeOcr)
    P.OcrEngine = FakeOcr
    try:
        cache = TranslationCache(os.path.join(os.path.dirname(__file__), "..", "data", "scroll_cache.db"))
        pipe = P.Pipeline(cache, target_lang="zh",
                          service=TranslateService(cache, primary=None), scene="desktop")
        pipe.start(1, 1.0)
        time.sleep(0.35)                      # 静止
        for step in range(1, 13):             # 连续向上滚 360px
            cur["off"] = step * 30
            time.sleep(0.05)
        time.sleep(0.8)                       # 停稳 + 全帧重读
        snap = pipe.store.snapshot()
        scrolling = pipe._scrolling
        pipe.stop()
    finally:
        P.ScreenCapturer, P.get_window_rect, O.OcrEngine = old_cap, old_rect, old_ocr
        P.OcrEngine = old_p_ocr
    expected = blocks_at(360)
    check(not scrolling, "停稳后滚动标志复位")
    check(len(snap) == len(expected), f"停稳后区域数={len(snap)}（期望{len(expected)}，无幽灵）")
    check(all(any(abs(r.rect[1] - b.rect[1]) <= 4 for b in expected) for r in snap),
          "剩余区域与停稳内容对齐")

    print("[6] 代码块识别（不翻译/不覆盖）")
    from .vision import looks_like_code
    mangled = ('"tenperature": e.7, "top_p";8.6, "top_k":28, '
               "'repetition_penalty\": 1.e5, \"max_tokens\": 4896")
    check(looks_like_code(mangled), "OCR 误读的 JSON 参数判为代码")
    json_multi = '{\n"temperature": 0.7,\n"top_p": 0.6,\n"top_k": 20,\n}'
    check(looks_like_code(json_multi), "多行 JSON 判为代码")
    prose1 = ("For 1.8B and 7B, we recommend using the following parameters "
              "for inference. Note that our models have a default system_prompt.")
    prose2 = ("For 30B-A3B, we recommend using the following parameters for "
              "inference. Note that our models do not have a default system_prompt.")
    check(not looks_like_code(prose1), "含 system_prompt 的自然语言段落不误判")
    check(not looks_like_code(prose2), "含 30B-A3B 的自然语言段落不误判")
    check(not looks_like_code("对于1.8B和7B模型，我们建议使用以下参数进行推理。"),
          "中文译文段落不误判")
    check(looks_like_code('"temperature": 0.7,'), "单行 JSON 键值判为代码")
    check(looks_like_code("{"), "单行花括号判为代码")
    check(not looks_like_code("Warning: do not exceed the limit"),
          "带冒号的普通 prose 不误判")

    print("\n结果：", "全部通过 ✓" if ok else "存在失败项 ✗")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())