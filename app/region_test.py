"""实时区域框选的端到端验证（真实桌面，不是离屏）。

开一个自绘英文窗口，把「翻译区域」限定在它上半部分：
  1. 流水线必须抓到这块屏幕区域（BitBlt + 固定 rect）
  2. OCR 只能看到区域内的文字（下半部分不能出现）
  3. 覆盖项的坐标必须落在 overlay 的逻辑尺寸内（物理/dpr）
  4. 覆盖层被 WDA 排除，不会把自己渲染的译文再抓回来（由 _wda_probe 单独验证）
翻译层换成桩，只验链路，不加载模型。

用法：.venv\\Scripts\\python.exe -m app.region_test
"""
from __future__ import annotations

import sys
import time

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from . import win32
from .pipeline import Pipeline

TOP_TEXT = "Top Line Alpha"
TOP_TEXT2 = "Second Line Beta"
BOTTOM_TEXT = "Bottom Line Omega"
WIN_W, WIN_H = 900, 400
ZONE_H = 180          # 只框上部 180 逻辑像素：包含两行，不含底部那行


class StubCache:
    hit_rate = 0.0


class StubService:
    """不加载模型的翻译桩：逐行回调，模拟流式上屏。"""

    def __init__(self) -> None:
        self.cache = StubCache()
        self.last_ms = 0.0
        self.last_engine = "stub"

    def translate(self, texts, _lang, on_line=None):
        outs = [f"[译]{t}" for t in texts]
        if on_line is not None:
            for i, out in enumerate(outs):
                on_line(i, out)
        return outs


class RegionDemo(QWidget):
    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                            Qt.Tool)
        self.setGeometry(100, 100, WIN_W, WIN_H)
        self.setWindowTitle("transE Region Probe")

    def paintEvent(self, _event):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(250, 250, 248))
        p.setPen(QColor(18, 18, 18))
        f = QFont("Arial")
        f.setPixelSize(30)
        p.setFont(f)
        p.drawText(30, 60, TOP_TEXT)
        p.drawText(30, 120, TOP_TEXT2)
        p.drawText(30, 300, BOTTOM_TEXT)
        p.end()


def run() -> int:
    win32.set_dpi_awareness()
    app = QApplication.instance() or QApplication([])
    demo = RegionDemo()
    demo.show()
    demo.raise_()

    result = {"code": 1}

    def finish(code: int, why: str = "") -> None:
        result["code"] = code
        if why:
            print(why)
        demo.close()
        app.quit()

    def step() -> None:
        try:
            hwnd = int(demo.winId())
            rect = win32.get_window_rect(hwnd)
            if not rect:
                return finish(1, "拿不到窗口矩形")
            x, y, w, h = rect
            scr = app.primaryScreen()
            dpr = float(scr.devicePixelRatio() or 1.0)
            # 只框上半部分（逻辑 180px），并把周围留 6px，避免把边框算进去
            region = (x + int(6 * dpr), y + int(6 * dpr),
                      w - int(12 * dpr), int(ZONE_H * dpr))
            mx, my, mw, mh = win32.monitor_rect_at(x + w // 2, y + h // 2) or (0, 0, 0, 0)
            print(f"窗口 {x},{y} {w}×{h} dpr={dpr} 显示器={mx},{my} {mw}×{mh}")
            print(f"框选区域（物理）{region}  逻辑尺寸 "
                  f"{region[2] / dpr:.0f}×{region[3] / dpr:.0f}")
            if region[0] < mx or region[1] < my or \
                    region[0] + region[2] > mx + mw or \
                    region[1] + region[3] > my + mh:
                return finish(1, "测试区域超出显示器，换台机器/改坐标再跑")

            pipe = Pipeline(None, target_lang="zh", service=StubService())
            got = {"items": [], "geom": None}

            def on_items(items):
                got["items"] = items
                if items:
                    print(f"  收到 {len(items)} 条覆盖项")
                    for it in items[:6]:
                        print(f"    {it.rect} {it.text!r}")

            def on_geom(gx, gy, gw, gh, gdpr):
                got["geom"] = (gx, gy, gw, gh, gdpr)

            pipe.items_ready.connect(on_items)
            pipe.geometry_changed.connect(on_geom)
            pipe.start(None, dpr, region=region)   # 与主窗一致：物理像素 / dpr
            t0 = time.perf_counter()

            def check() -> bool:
                items = got["items"]
                texts = [it.text for it in items]
                srcs = [it.text.replace("[译]", "") for it in items]
                hit_top = any(TOP_TEXT in s for s in srcs)
                hit_bottom = any(BOTTOM_TEXT in s for s in srcs)
                if hit_bottom:
                    finish(1, "✗ 区域外的底部文字被翻译了：区域裁剪失效")
                    return True
                if hit_top:
                    # 几何信号：物理区域应按启动时的 dpr 换算
                    if got["geom"] is None:
                        finish(1, "✗ 没有收到几何信号，覆盖层不会定位")
                        return True
                    gx, gy, gw, gh, gd = got["geom"]
                    if (gx, gy, gw, gh) != region:
                        finish(1, f"✗ 几何信号 {got['geom']} 与区域 {region} 不一致")
                        return True
                    # 覆盖项逻辑坐标必须落在 overlay 的逻辑尺寸内
                    max_w = region[2] / gd + 2
                    max_h = region[3] / gd + 2
                    for it in items:
                        ix, iy, iw, ih = it.rect
                        if ix < -2 or iy < -2 or ix + iw > max_w + 4 or iy + ih > max_h + 4:
                            finish(1, f"✗ 覆盖项越出区域：{it.rect} 区域逻辑 "
                                      f"{max_w:.0f}×{max_h:.0f}")
                            return True
                    print(f"✓ 区域翻译通过：{len(items)} 条，"
                          f"耗时 {time.perf_counter() - t0:.1f}s")
                    for it in items:
                        if TOP_TEXT in it.text or TOP_TEXT2 in it.text:
                            print(f"    {it.text!r}")
                    pipe.stop()
                    finish(0)
                    return True
                if time.perf_counter() - t0 > 12:
                    finish(1, f"✗ 12s 内没识别到上部文字（items={texts!r}）")
                    return True
                return False

            def poll() -> None:
                if not check():
                    QTimer.singleShot(200, poll)

            QTimer.singleShot(200, poll)
        except Exception:
            import traceback
            traceback.print_exc()
            finish(1)

    QTimer.singleShot(900, step)
    QTimer.singleShot(20000, lambda: finish(1, "✗ 超时"))
    app.exec()
    return result["code"]


if __name__ == "__main__":
    sys.exit(run())