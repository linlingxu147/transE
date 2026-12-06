"""生成浏览器扩展图标（extension/icons/icon{16,32,48,128}.png）。

用项目自带 .venv 的 Qt 离屏渲染，纯几何造型，不依赖中文字体
（offscreen 拿不到 CJK 字形，会渲染成方框——见 smoke_ui.py 的教训）。

造型语义与桌面版覆盖层一致：上面两道冷白是"原文"，
下面一道朱砂是"译文"，右侧圆点是引擎状态灯。

跑法：.venv\\Scripts\\python.exe tools\\make_extension_icons.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QBrush, QColor, QGuiApplication, QImage,
                           QLinearGradient, QPainter, QPainterPath, QPen)

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "extension" / "icons"

CANVAS = "#0D0F13"
WORLD = "#151920"
WORLD_2 = "#1B2029"
LINE = "#272D37"
INK = "#E4E8EF"
INK_DIM = "#8B94A3"
ACCENT = "#CE4A32"


def draw_master() -> QImage:
    """128×128 母版，小尺寸从它平滑缩放，保证四档造型一致。"""
    img = QImage(128, 128, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)

    # 圆角底：冷炭渐变 + 1px 描边（与桌面 MiniBar 同做法）
    r = QRectF(4, 4, 120, 120)
    path = QPainterPath()
    path.addRoundedRect(r, 26, 26)
    grad = QLinearGradient(0, 0, 0, 128)
    grad.setColorAt(0, QColor(WORLD_2))
    grad.setColorAt(1, QColor(WORLD))
    p.fillPath(path, QBrush(grad))
    p.setPen(QPen(QColor(LINE), 2))
    p.drawPath(path)

    # 三道"文字"：原文两道，译文一道朱砂
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(INK))
    p.drawRoundedRect(QRectF(28, 36, 72, 10), 5, 5)
    p.setBrush(QColor(INK_DIM))
    p.drawRoundedRect(QRectF(28, 58, 56, 10), 5, 5)
    p.setBrush(QColor(ACCENT))
    p.drawRoundedRect(QRectF(28, 80, 64, 10), 5, 5)
    # 状态灯
    p.drawEllipse(QPointF(101, 85), 5.5, 5.5)
    p.end()
    return img


def main() -> int:
    app = QGuiApplication(sys.argv)
    app.setApplicationName("transe-icons")
    OUT.mkdir(parents=True, exist_ok=True)
    master = draw_master()
    for size in (16, 32, 48, 128):
        img = master if size == 128 else master.scaled(
            size, size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        path = OUT / f"icon{size}.png"
        if not img.save(str(path)):
            print(f"保存失败：{path}")
            return 1
        print(f"  {path.name}  {img.width()}x{img.height()}")
    print("扩展图标生成完毕 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())