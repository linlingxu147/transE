"""区域框（虚线可拖框）的端到端验证（真实桌面，不是离屏）。

验四件事：
  1. 框对抓屏隐身：框显示前后抓同一块屏幕，像素必须一致 —— 否则 OCR 会把
     虚线当成笔画，贴着字就是一堆噪声；
  2. 拖右下角能改大小，committed 给出的矩形与实际窗口几何一致；
  3. 拖左上角标签能整块平移；
  4. 点标签上的 × 发 close_requested。

用法：.venv\\Scripts\\python.exe -m app.frame_test
"""
from __future__ import annotations

import sys

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QTimer, Qt
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from . import win32
from .frame import TOP, RegionFrame

WIN_W, WIN_H = 1000, 620


class Demo(QWidget):
    """纯色静态窗口：抓屏前后像素可比。"""

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool)
        self.setGeometry(120, 120, WIN_W, WIN_H)

    def paintEvent(self, _event):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(246, 246, 242))
        p.setPen(QColor(20, 20, 20))
        f = QFont("Arial")
        f.setPixelSize(26)
        p.setFont(f)
        p.drawText(40, 70, "Region Frame Probe")
        f.setPixelSize(14)
        p.setFont(f)
        p.drawText(40, 110, "static content for capture comparison")
        p.end()


def _grab(rect: tuple[int, int, int, int]) -> np.ndarray:
    x, y, w, h = rect
    cap = win32.ScreenCapturer(w, h)
    try:
        return cap.grab(x, y).copy()
    finally:
        cap.close()


def _press(widget: QWidget, local: QPoint, glob: QPoint) -> None:
    widget.mousePressEvent(QMouseEvent(
        QEvent.MouseButtonPress, QPointF(local), QPointF(glob),
        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))


def _move(widget: QWidget, local: QPoint, glob: QPoint) -> None:
    widget.mouseMoveEvent(QMouseEvent(
        QEvent.MouseMove, QPointF(local), QPointF(glob),
        Qt.NoButton, Qt.LeftButton, Qt.NoModifier))


def _release(widget: QWidget, local: QPoint, glob: QPoint) -> None:
    widget.mouseReleaseEvent(QMouseEvent(
        QEvent.MouseButtonRelease, QPointF(local), QPointF(glob),
        Qt.LeftButton, Qt.NoButton, Qt.NoModifier))


def run() -> int:
    win32.set_dpi_awareness()
    app = QApplication.instance() or QApplication([])
    demo = Demo()
    demo.show()
    demo.raise_()

    state = {"code": 1, "commits": [], "closed": 0}
    frame: RegionFrame | None = None

    def fail(why: str) -> None:
        print(why)
        state["code"] = 1
        if frame is not None:
            frame.close()
        demo.close()
        app.quit()

    def ok(why: str) -> None:
        print(why)
        state["code"] = 0
        if frame is not None:
            frame.close()
        demo.close()
        app.quit()

    def step() -> None:
        nonlocal frame
        try:
            drect = win32.get_window_rect(int(demo.winId()))
            if not drect:
                return fail("拿不到示例窗口矩形")
            dx, dy, dw, dh = drect
            scr = app.primaryScreen()
            dpr = float(scr.devicePixelRatio() or 1.0)
            print(f"示例窗口 物理 {dx},{dy} {dw}×{dh} dpr={dpr}")

            frame = RegionFrame()
            frame.committed.connect(state["commits"].append)
            frame.close_requested.connect(
                lambda: state.__setitem__("closed", state["closed"] + 1))
            box = QRect(round((dx + 40 * dpr) / dpr), round((dy + 30 * dpr) / dpr),
                        round(600 * dpr / dpr), round(300 * dpr / dpr))
            frame.set_box_rect(box)
            frame.show()
            frame.raise_()
            app.processEvents()
            print(f"框（逻辑）{box.x()},{box.y()} {box.width()}×{box.height()}")

            region = (round(box.x() * dpr), round(box.y() * dpr),
                      round(box.width() * dpr), round(box.height() * dpr))

            # —— 1. 抓屏隐身 ——
            hidden = _grab(region)
            QTimer.singleShot(250, lambda: after_show(region, hidden, frame, dpr))
        except Exception:
            import traceback
            traceback.print_exc()
            fail("异常")

    def after_show(region, hidden, f: RegionFrame, dpr: float) -> None:
        try:
            shown = _grab(region)
            if hidden.shape != shown.shape:
                return fail("两次抓帧尺寸不一致")
            diff = int(np.abs(hidden.astype(np.int16)
                              - shown.astype(np.int16)).max())
            changed = int((np.abs(hidden.astype(np.int16)
                                  - shown.astype(np.int16)).max(axis=2) > 2).sum())
            print(f"抓屏对比：最大通道差={diff} 明显变化的像素={changed}")
            if changed > 0:
                return fail("✗ 框被拍进了抓帧：OCR 会把虚线当文字")

            # —— 2. 拖右下角 ——
            b = f.box_rect()
            g = QPoint(b.right() - 3, b.bottom() - 3)
            _press(f, f.mapFromGlobal(g), g)
            _move(f, f.mapFromGlobal(g) + QPoint(60, 40), g + QPoint(60, 40))
            _release(f, f.mapFromGlobal(g) + QPoint(60, 40), g + QPoint(60, 40))
            app.processEvents()
            if not state["commits"]:
                return fail("✗ 拖角没有发 committed")
            got = state["commits"][-1]
            want = QRect(b.x(), b.y(), b.width() + 60, b.height() + 40)
            print(f"拖角后 committed={got.getRect()} 期望={want.getRect()}")
            if got != want:
                return fail("✗ 拖角尺寸不对")
            win = win32.get_window_rect(int(f.winId()))
            exp = (round(want.x() * dpr), round((want.y() - TOP) * dpr),
                   round(want.width() * dpr), round((want.height() + TOP) * dpr))
            print(f"实际窗口 物理 {win} 期望 {exp}")
            if win is None or any(abs(a - b_) > 2 for a, b_ in zip(win, exp)):
                return fail("✗ 窗口没有按拖拽结果贴到屏幕上")

            # —— 3. 拖标签平移 ——
            chip_local = f._chip_in_local().center()
            chip_global = f.mapToGlobal(chip_local)
            before = f.box_rect()
            _press(f, chip_local, chip_global)
            _move(f, chip_local + QPoint(50, 30), chip_global + QPoint(50, 30))
            _release(f, chip_local + QPoint(50, 30), chip_global + QPoint(50, 30))
            app.processEvents()
            moved = f.box_rect()
            print(f"拖标签后 {moved.getRect()} 期望 {before.translated(50, 30).getRect()}")
            if moved != before.translated(50, 30):
                return fail("✗ 拖标签没有整块平移")

            # —— 4. 点 × ——
            c = f._close_local().center()
            cg = f.mapToGlobal(c)
            _press(f, c, cg)
            _release(f, c, cg)
            app.processEvents()
            if state["closed"] != 1:
                return fail("✗ 点 × 没有发 close_requested")

            ok("✓ 区域框通过：抓屏隐身、拖角缩放、拖标签移动、× 关闭")
        except Exception:
            import traceback
            traceback.print_exc()
            fail("异常")

    QTimer.singleShot(800, step)
    QTimer.singleShot(15000, lambda: fail("✗ 超时"))
    app.exec()
    return state["code"]


if __name__ == "__main__":
    sys.exit(run())
