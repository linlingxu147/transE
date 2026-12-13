"""界面冒烟：真实平台插件下渲染全部页签并截图。

不使用 offscreen——offscreen 拿不到中文字体，会渲染成方框。
也不加载翻译引擎：这一步只验版式，模型加载放在各自的冒烟里，
省得每次截图都等一遍几百 MB 的权重。
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from . import win32
from .main import ControlPanel
from .translate import TranslateService
from .ui_kit import apply as apply_theme

OUT = Path(__file__).resolve().parent.parent / "data"

# 版式冒烟只验 UI：跳过引擎自动加载与多语预热
ControlPanel._autoload_model = lambda self: None
TranslateService.warm_multi = lambda self: None

# (文件名, 页签序号, 宽, 高)
SHOTS = [
    ("ui_live.png", 0, 680, 620),
    ("ui_voice.png", 1, 680, 620),
    ("ui_text.png", 2, 680, 620),
    ("ui_study.png", 3, 680, 620),
    ("ui_files.png", 4, 680, 620),
    ("ui_game.png", 5, 680, 620),
    ("ui_lab.png", 6, 680, 620),
    ("ui_models.png", 7, 680, 620),
    # 宽窗：内容列应当居中且不再拉成横带
    ("ui_wide_live.png", 0, 1024, 768),
    ("ui_wide_models.png", 7, 1024, 768),
    # 最小窗：两列表单叠单列、页签不溢出
    ("ui_min_live.png", 0, 560, 560),
    ("ui_min_models.png", 7, 560, 560),
]


def main() -> int:
    win32.set_dpi_awareness()
    app = QApplication(sys.argv)
    app.setApplicationName("transE")
    apply_theme(app)
    OUT.mkdir(exist_ok=True)
    win = ControlPanel()
    win.resize(680, 620)
    win.show()

    state = {"i": 0}

    def step():
        i = state["i"]
        if i >= len(SHOTS):
            print("界面冒烟通过 ✓")
            app.quit()
            return
        name, tab, w, h = SHOTS[i]
        win.resize(w, h)
        win.tabs.setCurrentIndex(tab)
        QTimer.singleShot(650, lambda: grab(name))

    def grab(name):
        pix = win.grab()
        pix.save(str(OUT / name))
        print(f"  {name}  {pix.width()}x{pix.height()}")
        state["i"] += 1
        QTimer.singleShot(160, step)

    QTimer.singleShot(900, step)
    QTimer.singleShot(40000, app.quit)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())