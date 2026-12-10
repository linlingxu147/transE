"""界面冒烟：真实平台插件下渲染四个页签并截图。

不使用 offscreen——offscreen 拿不到中文字体，会渲染成方框。
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from . import win32
from .main import ControlPanel
from .ui_kit import apply as apply_theme

OUT = Path(__file__).resolve().parent.parent / "data"


def main() -> int:
    win32.set_dpi_awareness()
    app = QApplication(sys.argv)
    app.setApplicationName("transE")
    apply_theme(app)
    OUT.mkdir(exist_ok=True)
    win = ControlPanel()
    win.resize(680, 620)
    win.show()

    shots = [("ui_live.png", 0), ("ui_voice.png", 1),
             ("ui_text.png", 2), ("ui_files.png", 3),
             ("ui_game.png", 4), ("ui_models.png", 5)]
    state = {"i": 0}

    def step():
        i = state["i"]
        if i >= len(shots):
            print("界面冒烟通过 ✓")
            app.quit()
            return
        name, tab = shots[i]
        win.tabs.setCurrentIndex(tab)
        QTimer.singleShot(700, lambda: grab(name))

    def grab(name):
        pix = win.grab()
        path = OUT / name
        pix.save(str(path))
        print(f"  {name}  {pix.width()}x{pix.height()}")
        state["i"] += 1
        QTimer.singleShot(200, step)

    QTimer.singleShot(2500, step)   # 等本地模型后台加载
    QTimer.singleShot(30000, app.quit)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
