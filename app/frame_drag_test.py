"""区域框的真实鼠标拖拽验证：用 SendInput 发真的按下/移动/松开。

`app.frame_test` 是用合成 QMouseEvent 直接调 mousePressEvent 的，测的是逻辑；
这里补另一半：消息真的从系统进来，边带的命中、隐式鼠标捕获、松手提交这条链
在真机上成立。

两条踩过的坑，改这个文件前先看：
  * **输入必须在别的线程里发**。主线程 `time.sleep` 会把 Qt 事件循环堵死，
    六条移动消息全挤到松手之后才派发，量出来的位移是假的（会让一个好好的
    拖拽看起来只走了一半）。
  * **物理像素不是逻辑像素**。dpr=1.5 时把光标移 90 物理 px，框走的是 60
    逻辑 px。曾经按 60 物理 px 去期望 60 逻辑 px，误判成"拖拽有滞后"。

用法：.venv\\Scripts\\python.exe -m app.frame_drag_test
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import wintypes

from PySide6.QtCore import QRect, QTimer
from PySide6.QtWidgets import QApplication

from . import win32
from .frame import RegionFrame

INPUT_MOUSE, MOVE, ABS, DOWN, UP = 0, 0x0001, 0x8000, 0x0002, 0x0004
BOX = QRect(400, 300, 600, 300)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _send(flags: int, x: int, y: int) -> None:
    """绝对坐标发送：SendInput 要 0..65535 的归一化值。"""
    u = ctypes.WinDLL("user32", use_last_error=True)
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(int(x * 65535 / max(1, sw - 1)),
                        int(y * 65535 / max(1, sh - 1)),
                        0, flags | ABS, 0, None)
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def run() -> int:
    win32.set_dpi_awareness()
    app = QApplication.instance() or QApplication([])

    frame = RegionFrame()
    frame.set_box_rect(BOX)
    frame.show()
    frame.raise_()

    dpr = float(app.primaryScreen().devicePixelRatio() or 1.0)
    state: dict = {"code": 1, "commits": []}
    frame.committed.connect(state["commits"].append)

    def drag() -> None:
        px = int(BOX.x() * dpr) + 3          # 左带里侧 3 物理 px
        py = int(BOX.y() * dpr) + int(BOX.height() * dpr) // 2
        _send(MOVE, px, py)
        time.sleep(0.2)
        _send(DOWN, px, py)
        time.sleep(0.2)
        for i in range(1, 7):                # 一步 15 物理 px，共 90 = 60 逻辑
            _send(MOVE, px - 15 * i, py)
            time.sleep(0.1)
        time.sleep(0.2)
        _send(UP, px - 90, py)

    def check() -> None:
        got = frame.box_rect()
        want = QRect(BOX.x() - 60, BOX.y(), BOX.width() + 60, BOX.height())
        commits = state["commits"]
        print(f"框 逻辑 {got.getRect()} 期望 {want.getRect()}")
        print(f"committed={[c.getRect() for c in commits]}")
        okk = got == want and len(commits) == 1 and commits[0] == want
        if okk:
            print("✓ 真实鼠标拖拽通过：左带拖 60 逻辑 px，框正好走 60，提交一次")
            state["code"] = 0
        else:
            print("✗ 真实鼠标拖拽失败")
        frame.close()
        app.quit()

    def start() -> None:
        threading.Thread(target=drag, daemon=True).start()
        QTimer.singleShot(2600, check)

    QTimer.singleShot(900, start)
    QTimer.singleShot(12000, app.quit)       # 兜底，别把测试挂死
    app.exec()
    return state["code"]


if __name__ == "__main__":
    code = run()
    sys.stdout.flush()
    # Qt 退出阶段偶发 0xC0000005（既有问题），这里的返回码必须干净
    os._exit(code)
