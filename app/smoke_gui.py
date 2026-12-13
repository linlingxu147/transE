"""GUI 冒烟：真实开一个覆盖层盖在英文窗口上，跑 5 秒后截图退出。

验证的是最容易翻车的部分：置顶透明窗、鼠标穿透、抓屏排除、三线程 pipeline。
运行时屏幕上会出现两个窗口，约 5 秒后自动关闭。
"""
from __future__ import annotations

import sys
import time

import cv2
import numpy as np
from PySide6.QtCore import QRect, QTimer
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from . import win32
from .e2e_test import make_mockup
from .overlay import Overlay
from .pipeline import Pipeline
from .translate import TranslationCache


class DemoWindow(QWidget):
    def __init__(self, bgr: np.ndarray):
        super().__init__()
        self.setWindowTitle("transE Smoke Target")
        h, w = bgr.shape[:2]
        qimg = QImage(bgr.data, w, h, 3 * w, QImage.Format_BGR888).copy()
        self._pix = QPixmap.fromImage(qimg)
        self.resize(w, h)

    def paintEvent(self, _e):  # noqa: N802
        p = QPainter(self)
        p.drawPixmap(0, 0, self._pix)
        p.end()


def main() -> int:
    win32.set_dpi_awareness()
    app = QApplication(sys.argv)

    demo = DemoWindow(make_mockup())
    demo.move(200, 160)
    demo.show()

    overlay = Overlay()
    pipeline = Pipeline(TranslationCache("data/smoke_cache.db"), target_lang="zh")

    state = {"items": 0, "frames": 0, "shot": None}

    def place():
        hwnd = int(demo.winId())
        rect = win32.get_window_rect(hwnd)
        if not rect:
            return
        x, y, w, h = rect
        dpr = demo.screen().devicePixelRatio() if demo.screen() else 1.0
        overlay.setGeometry(QRect(int(x / dpr), int(y / dpr), int(w / dpr), int(h / dpr)))
        overlay.show()
        overlay.raise_()
        pipeline.start(hwnd, dpr)
        print(f"覆盖层 {overlay.geometry()}  dpr={dpr}  目标 {w}×{h}")

    def on_items(items):
        state["items"] = len(items)
        overlay.set_items(items)

    def on_stats(s):
        state["frames"] = s["fps"]
        print(f"  fps={s['fps']:.1f} 区域={s['regions']} OCR={s['ocr_calls']} "
              f"缓存={s['cache_hit']}% 引擎={s['engine']}")

    pipeline.items_ready.connect(on_items)
    pipeline.stats_ready.connect(on_stats)
    pipeline.status.connect(lambda m: print("  [status]", m))
    pipeline.warn.connect(lambda m: print("  [warn]", m))
    pipeline.fatal.connect(lambda m: print("  [fatal]", m))

    def shoot():
        hwnd = int(overlay.winId())
        # 临时取消抓屏排除，否则截不到覆盖层
        win32.user32.SetWindowDisplayAffinity(hwnd, 0)
        time.sleep(0.35)
        rect = win32.get_window_rect(int(demo.winId()))
        if rect:
            x, y, w, h = rect
            cap = win32.ScreenCapturer(w, h)
            frame = cap.grab(x, y)
            cap.close()
            path = "data/smoke_overlay.png"
            cv2.imwrite(path, frame[:, :, :3])
            state["shot"] = path
            print(f"截图已保存 {path}  ({w}×{h})")

    QTimer.singleShot(600, place)
    QTimer.singleShot(5200, shoot)
    QTimer.singleShot(6000, app.quit)

    app.exec()

    pipeline.stop()
    ok = state["items"] > 0 and state["shot"]
    print(f"\n渲染区域 {state['items']} 个，截图 {state['shot']}")
    print("GUI 冒烟通过 ✓" if ok else "GUI 冒烟失败 ✗（未渲染任何区域）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
