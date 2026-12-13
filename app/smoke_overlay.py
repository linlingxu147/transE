"""浮层版式冒烟：功能条 / 字幕条 / 悬停词卡 / 覆盖贴条，各出浅底与深底两张。

这些控件都是置顶无边框窗，平时压在别人的画面上，主窗截图看不到它们。
这里把它们单独 grab 出来，贴到浅色（网页）与深色（游戏）两种底上对照。

    python -m app.smoke_overlay
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from . import glyphs
from .main import ControlPanel
from .overlay import OverlayItem, paint_items
from .subtitle import SubtitleBar
from .translate import TranslateService
from .ui_kit import apply as apply_theme

OUT = Path(__file__).resolve().parent.parent / "data"
LIGHT = QColor("#F2F0EA")     # 网页底
DARK = QColor("#0E1014")      # 游戏底

# 这两条跳过引擎加载：本机加载模型会把进程撑崩（原生侧 alloc abort）
ControlPanel._autoload_model = lambda self: None
TranslateService.warm_multi = lambda self: None


def compose(widget, bg: QColor, pad: int = 18) -> QPixmap:
    """把透明浮层贴到一块底色上，四周留白，方便看边界。

    注意 devicePixelRatio：截图像素是物理像素，QPixmap.width() 给的是逻辑宽度，
    直接 drawPixmap(x, y, pm) 会按逻辑尺寸摆一张 1.5 倍的图，右下角被裁掉。
    """
    shot = widget.grab()
    dpr = shot.devicePixelRatio() or 1.0
    pw, ph = int(shot.width() * dpr), int(shot.height() * dpr)
    out = QPixmap(pw + pad * 2, ph + pad * 2)
    out.fill(bg)
    p = QPainter(out)
    p.drawPixmap(QRectF(pad, pad, pw, ph), shot, QRectF(shot.rect()))
    p.end()
    return out


def _page(bg: QColor, on_dark: bool) -> QImage:
    """假页面：几行英文原文，模拟真实文档。贴条压在真实内容上才看得出效果。"""
    w, h = 780, 210
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(bg)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    src = QColor(255, 255, 255) if on_dark else QColor(20, 20, 20)
    src.setAlpha(90 if on_dark else 160)
    p.setPen(src)
    f = p.font()
    f.setPixelSize(14)
    p.setFont(f)
    for i in range(5):
        p.drawText(QRectF(16, 14 + i * 38, 700, 24),
                   int(Qt.AlignLeft | Qt.AlignVCenter),
                   "The original sentence stays right here, line after line.")
    p.end()
    return img


def strips(bg: QColor, on_dark: bool) -> QImage:
    """三种皮肤各铺一遍：暖炭贴条 / 薄底 / 只换字，纵向拼成一张对照图。"""
    page = _page(bg, on_dark)
    rows = [
        (1, (16, 18, 300, 22), "开始屏幕翻译"),
        (2, (16, 56, 220, 26), "选择目标窗口"),
        (3, (16, 94, 360, 22), "每一行都按原文的字号贴着排"),
        (4, (16, 132, 300, 22), "译文不淡入，直接换字"),
    ]
    fg = (255, 255, 255) if on_dark else (0, 0, 0)
    panels = []
    for skin, name in (("slip", "SLIP · 替换式（默认）"),
                       ("glass", "GLASS · 块底"),
                       ("minimal", "MINIMAL · 只换字")):
        img = page.copy()
        items = []
        for rid, rect, text in rows:
            x, y, rw, rh = rect
            c = img.pixelColor(x + rw // 2, y + rh // 2)
            items.append(OverlayItem(rid, rect, text, fg,
                                     (c.blue(), c.green(), c.red()), rid))
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        paint_items(p, items, QRectF(0, 0, img.width(), img.height()),
                    draw_patch=False, skin=skin)
        p.setPen(QColor(255, 255, 255, 90) if on_dark else QColor(0, 0, 0, 90))
        f = p.font()
        f.setPixelSize(10)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.6)
        p.setFont(f)
        p.drawText(QRectF(16, img.height() - 22, 400, 14),
                   int(Qt.AlignLeft | Qt.AlignVCenter), name)
        p.end()
        panels.append(img)

    out = QImage(page.width(), sum(p.height() for p in panels) + 10 * (len(panels) - 1),
                 QImage.Format_ARGB32)
    out.fill(bg)
    p = QPainter(out)
    y = 0
    for im in panels:
        p.drawImage(0, y, im)
        y += im.height() + 10
    p.end()
    return out


def main() -> None:
    app = QApplication(sys.argv)
    apply_theme(app)
    OUT.mkdir(exist_ok=True)

    win = ControlPanel()
    win.mini.apply_status("run", "翻译中", "Visual Studio Code · 设置页",
                          "1.0s · CUDA")
    win.mini.sync_width()
    win.mini.show()
    win.mini.apply_status("run", "翻译中", "Visual Studio Code · 设置页",
                          "1.0s · CUDA")

    sub = SubtitleBar()
    sub.set_text("Load the model before you start the session.",
                 "开始会话之前先把模型加载好，否则第一句会等很久。",
                 "Whisper small · 本地")

    def grab_all() -> None:
        try:
            _grab()
            print("浮层冒烟通过 ✓")
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            app.quit()  # 截图里出错也必须退出，否则 QTimer 槽里抛异常会让 event loop 挂死

    def _grab() -> None:
        app.processEvents()
        mini = win.mini
        primary = win.mini_start  # 按钮挂在主窗口上，不在 MiniBar 里
        mini.apply_status("run", "翻译中", "Visual Studio Code · 设置页", "1.0s · CUDA")
        compose(mini, LIGHT).save(str(OUT / "ov_mini_light.png"))
        compose(mini, DARK).save(str(OUT / "ov_mini_dark.png"))

        # 三态对照：待机 / 运行 / 暂停，主键文案与图标必须一眼能分
        states = []
        for state, word, icon, status in (
            ("idle", "开始", "play", "待机"),
            ("run", "暂停", "pause", "翻译中"),
            ("pause", "继续", "play", "已暂停"),
        ):
            mini.apply_status(state, status, "Visual Studio Code · 设置页", "1.0s · CUDA")
            primary.setText(word)
            primary.setIcon(glyphs.icon(icon, "#FBF3F0", 12))
            app.processEvents()
            states.append(compose(mini, LIGHT, pad=10).toImage())
        stack = QPixmap(states[0].width(),
                        sum(im.height() for im in states) + 8 * (len(states) - 1))
        stack.fill(LIGHT)
        p = QPainter(stack)
        y = 0
        for im in states:
            p.drawImage(0, y, im)
            y += im.height() + 8
        p.end()
        stack.save(str(OUT / "ov_mini_states.png"))

        compose(sub, LIGHT).save(str(OUT / "ov_subtitle_light.png"))
        compose(sub, DARK).save(str(OUT / "ov_subtitle_dark.png"))
        strips(LIGHT, False).save(str(OUT / "ov_strips_light.png"))
        strips(DARK, True).save(str(OUT / "ov_strips_dark.png"))
        print("浮层冒烟通过 ✓")
        app.quit()

    QTimer.singleShot(900, grab_all)
    app.exec()


if __name__ == "__main__":
    main()