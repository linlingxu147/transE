"""真实窗口链路验证：开一个英文窗口 → 抓帧 → 差分 → OCR → 翻译 → 合成。

和 e2e_test 的区别：这边走的是真实的 HWND 捕获（DWM 边框、DPI、分层窗口），
能验证坐标系是否正确；e2e_test 用的是内存里的合成图。
"""
from __future__ import annotations

import sys
import time

import cv2
import numpy as np
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from . import win32
from .e2e_test import make_mockup


class DemoWindow(QWidget):
    def __init__(self, bgr: np.ndarray):
        super().__init__()
        self.setWindowTitle("transE Demo Window")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        h, w = bgr.shape[:2]
        qimg = QImage(bgr.data, w, h, 3 * w, QImage.Format_BGR888).copy()
        self._pix = QPixmap.fromImage(qimg)
        self.resize(w, h)

    def paintEvent(self, _event):  # noqa: N802
        p = QPainter(self)
        p.drawPixmap(0, 0, self._pix)
        p.end()


def run() -> int:
    app = QApplication.instance() or QApplication([])
    bgr = make_mockup()
    demo = DemoWindow(bgr)
    demo.show()
    demo.raise_()

    result = {"code": 1}

    def step():
        try:
            hwnd = int(demo.winId())
            rect = win32.get_window_rect(hwnd)
            print(f"窗口句柄 {hwnd:#x}  物理矩形 {rect}")
            if not rect:
                print("拿不到窗口矩形")
                return
            x, y, w, h = rect
            cap = win32.ScreenCapturer(w, h)
            t0 = time.perf_counter()
            frame = cap.grab(x, y)[:, :, :3]
            cap.close()
            print(f"抓帧 {(time.perf_counter() - t0) * 1000:.1f}ms  {w}×{h}")

            from .ocr import OcrEngine
            from .store import RegionStore
            from .translate import TranslationCache, TranslateService
            from .vision import TileDiffer, group_lines, merge_paragraphs, should_translate

            frame_bgra = cv2.cvtColor(frame, cv2.COLOR_BGR2BGRA)
            differ = TileDiffer()
            rois = differ.compute(frame_bgra)
            print(f"差分 {differ.last_cost_ms:.2f}ms  ROI={rois}")

            engine = OcrEngine()
            blocks = []
            t0 = time.perf_counter()
            for r in rois:
                rx, ry, rw, rh = r
                crop = np.ascontiguousarray(frame[ry:ry + rh, rx:rx + rw])
                blocks.extend(engine.run(crop, offset=(rx, ry)))
            print(f"OCR {(time.perf_counter() - t0) * 1000:.0f}ms  块 {len(blocks)}")

            lines = merge_paragraphs(group_lines(blocks))
            kept = [b for b in lines if should_translate(b.text, "zh")]
            print(f"合成 {len(lines)} 行，保留 {len(kept)} 行")

            store = RegionStore()
            pending = store.replace_rect((0, 0, w, h), kept, frame_bgra)
            cache = TranslationCache("data/live_cache.db")
            svc = TranslateService(cache)
            outs = svc.translate([r.src for r in pending], "zh")
            for r, o in zip(pending, outs):
                store.apply_translation(r.rid, r.rev, o)

            from .overlay import OverlayItem, bgra_to_qimage, paint_items
            from PySide6.QtCore import QRectF

            items = [OverlayItem(rid=r.rid, rect=r.rect, text=r.tgt, fg=r.fg,
                                 bg=r.bg, rev=r.rev, patch=bgra_to_qimage(r.patch))
                     for r in store.snapshot() if r.tgt]
            qimg = QImage(frame_bgra.data, w, h, 4 * w, QImage.Format_ARGB32).copy()
            painter = QPainter(qimg)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setRenderHint(QPainter.TextAntialiasing, True)
            paint_items(painter, items, QRectF(0, 0, w, h))
            painter.end()
            qimg.save("data/live_result.png")
            cv2.imwrite("data/live_capture.png", frame)
            print(f"区域 {len(items)} 个，已保存 data/live_result.png")
            for r in store.snapshot():
                if r.tgt:
                    print(f"  {r.src!r} → {r.tgt!r}")
            result["code"] = 0
        except Exception as exc:
            import traceback
            traceback.print_exc()
        finally:
            demo.close()
            app.quit()

    QTimer.singleShot(1500, step)
    app.exec()
    return result["code"]


if __name__ == "__main__":
    sys.exit(run())
