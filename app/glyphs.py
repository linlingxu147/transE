"""功能条图标：Phosphor fill（MIT），viewBox 256，单字重。

不套字体字形（offscreen 会渲染成方框），也不手搓 24×24 描边：
取 Phosphor 路径后用 QtSvg 渲染成 QPixmap，颜色吃界面令牌。
"""
from __future__ import annotations

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

# Phosphor fill · 实心造型（同屏唯一字重）。
# 12–14px 下描边字重笔画过细（play 读作小旗、pause 读作拱门），故取 fill。
# grip 例外：六点本身即实心圆点，与 fill 的点几何一致，不带 fill 的底板。
_PATHS = {
    "play": "M240,128a15.74,15.74,0,0,1-7.6,13.51L88.32,229.65a16,16,0,0,1-16.2.3A15.86,15.86,0,0,1,64,216.13V39.87a15.86,15.86,0,0,1,8.12-13.82,16,16,0,0,1,16.2.3L232.4,114.49A15.74,15.74,0,0,1,240,128Z",
    "pause": "M216,48V208a16,16,0,0,1-16,16H160a16,16,0,0,1-16-16V48a16,16,0,0,1,16-16h40A16,16,0,0,1,216,48ZM96,32H56A16,16,0,0,0,40,48V208a16,16,0,0,0,16,16H96a16,16,0,0,0,16-16V48A16,16,0,0,0,96,32Z",
    "stop": "M216,56V200a16,16,0,0,1-16,16H56a16,16,0,0,1-16-16V56A16,16,0,0,1,56,40H200A16,16,0,0,1,216,56Z",
    "expand": "M93.66,202.34A8,8,0,0,1,88,216H48a8,8,0,0,1-8-8V168a8,8,0,0,1,13.66-5.66ZM88,40H48a8,8,0,0,0-8,8V88a8,8,0,0,0,13.66,5.66l40-40A8,8,0,0,0,88,40ZM211.06,160.61a8,8,0,0,0-8.72,1.73l-40,40A8,8,0,0,0,168,216h40a8,8,0,0,0,8-8V168A8,8,0,0,0,211.06,160.61ZM208,40H168a8,8,0,0,0-5.66,13.66l40,40A8,8,0,0,0,216,88V48A8,8,0,0,0,208,40Z",
    "dock": "M216,40H40A16,16,0,0,0,24,56V200a16,16,0,0,0,16,16H216a16,16,0,0,0,16-16V56A16,16,0,0,0,216,40Zm0,160H88V56H216V200Z",
    "pin": "M160,32H96A24,24,0,0,0,72,56V96a24,24,0,0,0,24,24h8v72a8,8,0,0,0,16,0V120h8a24,24,0,0,0,24-24V56A24,24,0,0,0,160,32Z",
    "grip": "M104,60A12,12,0,1,1,92,48,12,12,0,0,1,104,60Zm60,12a12,12,0,1,0-12-12A12,12,0,0,0,164,72ZM92,116a12,12,0,1,0,12,12A12,12,0,0,0,92,116Zm72,0a12,12,0,1,0,12,12A12,12,0,0,0,164,116ZM92,184a12,12,0,1,0,12,12A12,12,0,0,0,92,184Zm72,0a12,12,0,1,0,12,12A12,12,0,0,0,164,184Z",
    # 文本页「截图翻译」用 regular：15px 下线形比实心方块更读得出「裁切框」
    "crop": "M240,192a8,8,0,0,1-8,8H200v32a8,8,0,0,1-16,0V200H64a8,8,0,0,1-8-8V72H24a8,8,0,0,1,0-16H56V24a8,8,0,0,1,16,0V184H232A8,8,0,0,1,240,192ZM96,72h88v88a8,8,0,0,0,16,0V64a8,8,0,0,0-8-8H96a8,8,0,0,0,0,16Z",
}


def pixmap(name: str, color: str, px: int = 14) -> QPixmap:
    """2× 超采样渲染（dpr 保持 1，交给 QIcon 平滑缩到目标尺寸）。

    不设 dpr=2：QPainter 在 dpr2 pixmap 上按逻辑坐标作画，
    与 QSvgRenderer 的目标矩形换算冲突，实测图标被裁/缩半。
    """
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" '
        f'fill="{color}"><path d="{_PATHS[name]}"/></svg>'
    )
    pm = QPixmap(px * 2, px * 2)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    QSvgRenderer(QByteArray(svg.encode("utf-8"))).render(
        p, QRectF(0, 0, px * 2, px * 2))
    p.end()
    return pm


def icon(name: str, color: str, px: int = 14) -> QIcon:
    return QIcon(pixmap(name, color, px))


def icon_size(px: int = 14) -> QSize:
    return QSize(px, px)