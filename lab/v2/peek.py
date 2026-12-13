"""E2 — "按住即译"翻译膜原型（第二轮重设计）。

交互主张：译文不是常驻的膏药，而是一层可以"按住 peek、松开即走"的膜。
按住右 Ctrl（或 F9 切换）→ 整屏译文 140ms 淡入；松开 → 120ms 淡出。
渲染主张：译文样式从原像素提取（字色/字号/字重/背景），看起来"原生长在那里"，
而不是贴一块不透明底。另含 ruby 行间注模式（原文保留，译文小字注在行上方）。

通道：整屏 BitBlt → Windows OCR 快车道 → Hy-MT3 批量翻译（带缓存）→ 样式匹配渲染。
验证：DPR1.5 对齐、鼠标穿透、不抢焦点、自排除(WDA_EXCLUDEFROMCAPTURE)、动画帧时。

运行：.venv/Scripts/python.exe lab/v2/peek.py --auto   （自动演示+取证后退出）
      .venv/Scripts/python.exe lab/v2/peek.py           （交互：按住右Ctrl peek，F8切模式，F9切换，Esc退出）
"""
from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
V2 = Path(__file__).resolve().parent
EV = V2 / "evidence"
EV.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / "lab"))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtCore import Qt, QTimer, QRectF, QPointF  # noqa: E402
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QGuiApplication,  # noqa: E402
                           QPainter, QLinearGradient, QPen)
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import labkit  # noqa: E402
from app import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
DPR = 1.0  # 在 QApplication 创建后重新取真实值

# ---------------------------------------------------------------- win32
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x2, 0x1, 0x10
WDA_EXCLUDEFROMCAPTURE = 0x11
WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
VK_RCONTROL, VK_F8, VK_F9, VK_ESCAPE = 0xA3, 0x77, 0x78, 0x1B
VK_F5, VK_F12 = 0x74, 0x7B


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_int,
                              wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_long
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND


def set_ex_style(hwnd, add):
    cur = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, cur | add)


def exclude_from_capture(hwnd, on=True):
    ctypes.windll.user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd),
                                                  WDA_EXCLUDEFROMCAPTURE if on else 0)


# ---------------------------------------------------------------- demo target
class DemoTarget(QWidget):
    """一个"外语应用"窗口：浅色设置面板 + 深色面板 + 正文，供 OCR/样式提取。"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Settings — ForeignApp")
        self.setFixedSize(920, 660)
        self.move(140, 110)

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(247, 248, 250))
        p.setPen(QColor(28, 30, 33))
        f = QFont("Segoe UI"); f.setPixelSize(26); f.setBold(True); p.setFont(f)
        p.drawText(36, 52, "Application Settings")
        f.setPixelSize(16); f.setBold(True); p.setFont(f)
        p.setPen(QColor(60, 64, 67)); p.drawText(36, 96, "General")
        rows = ["Open settings file", "Save changes automatically",
                "Apply filters on startup", "Restore defaults"]
        f.setPixelSize(15); f.setBold(False); p.setFont(f)
        p.setPen(QColor(32, 33, 36))
        for i, r in enumerate(rows):
            p.drawText(52, 130 + i * 34, r)
        # 深色面板（浅字深底，检验样式提取）
        p.fillRect(36, 280, 848, 120, QColor(30, 33, 40))
        p.setPen(QColor(232, 234, 237))
        f.setPixelSize(18); f.setBold(True); p.setFont(f)
        p.drawText(60, 320, "Display")
        f.setPixelSize(15); f.setBold(False); p.setFont(f)
        p.setPen(QColor(210, 213, 218))
        p.drawText(60, 352, "Graphics quality")
        p.drawText(60, 380, "Press ESC to resume")
        p.setPen(QColor(138, 180, 248)); p.drawText(620, 380, "Enable vertical sync")
        # 正文段落（行距宽松，供 ruby 模式）
        p.setPen(QColor(32, 33, 36))
        f.setPixelSize(15); p.setFont(f)
        para = ["The quick brown fox jumps over the lazy dog.",
                "A small paragraph of English text that should be",
                "translated in place, keeping layout and style.",
                "Reading mode preserves the original sentences."]
        for i, line in enumerate(para):
            p.drawText(36, 450 + i * 40, line)
        p.setPen(QColor(26, 115, 232)); p.drawText(36, 630, "Restore defaults")
        p.end()


# ---------------------------------------------------------------- style extraction
@dataclass
class Region:
    rect: QRectF          # logical
    text: str             # translation
    src: str
    fg: QColor
    bg: QColor
    grad: tuple | None    # (left QColor, right QColor)
    font_px: float        # logical
    bold: bool


def extract_style(frame, rect):
    x, y, w, h = rect
    H, W = frame.shape[:2]
    x0, y0 = max(0, x - 3), max(0, y - 3)
    x1, y1 = min(W, x + w + 3), min(H, y + h + 3)
    box = frame[y0:y1, x0:x1].astype(np.int16)
    # 边框环（避开文字本体）
    ring = np.concatenate([box[:3].reshape(-1, 4), box[-3:].reshape(-1, 4),
                           box[:, :3].reshape(-1, 4), box[:, -3:].reshape(-1, 4)])
    bg_med = np.median(ring[:, :3], axis=0)
    inside = frame[y:y + h, x:x + w].astype(np.int16)
    if inside.size == 0:
        return None
    dist = np.linalg.norm(inside[:, :, :3] - bg_med, axis=2)
    thr = max(40.0, dist.max() * 0.45)
    mask = dist > thr
    fg_med = np.median(inside[:, :, :3][mask], axis=0) if mask.any() else bg_med
    density = float(mask.mean())
    quant = (ring[:, :3] // 24)
    uniq = len(np.unique(quant[:, 0] * 100 + quant[:, 1] * 10 + quant[:, 2]))
    flat = uniq <= 10
    grad = None
    if not flat:
        left = np.median(box[:, :3, :].reshape(-1, 4)[:, :3], axis=0)
        right = np.median(box[:, -3:, :].reshape(-1, 4)[:, :3], axis=0)
        grad = (QColor(int(left[2]), int(left[1]), int(left[0])),
                QColor(int(right[2]), int(right[1]), int(right[0])))
    def qc(v):
        return QColor(int(v[2]), int(v[1]), int(v[0]))
    return {"fg": qc(fg_med), "bg": qc(bg_med), "grad": grad,
            "font_px": h * 0.74, "bold": density > 0.30, "flat": flat}


# ---------------------------------------------------------------- membrane
class Membrane(QWidget):
    def __init__(self):
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                 | Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus)
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        geo = QGuiApplication.primaryScreen().geometry()
        self.setGeometry(geo)
        self.regions: list[Region] = []
        self.mode = "native"
        self.alpha = 0.0
        self.target = 0.0
        self.paint_ms: list[float] = []
        self._hwnd = 0
        self._timer = QTimer(self); self._timer.setInterval(16)
        self._timer.timeout.connect(self._step)
        self._last = time.perf_counter()

    def showEvent(self, e):
        self._hwnd = int(self.winId())
        set_ex_style(self._hwnd, WS_EX_LAYERED | WS_EX_TRANSPARENT
                     | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
        user32.SetWindowPos(wintypes.HWND(self._hwnd), HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        exclude_from_capture(self._hwnd, True)
        super().showEvent(e)

    def fade_to(self, t):
        self.target = t
        self._last = time.perf_counter()
        if not self._timer.isActive():
            self._timer.start()

    def _step(self):
        now = time.perf_counter()
        dt = now - self._last; self._last = now
        dur = 0.14 if self.target > self.alpha else 0.12
        step = dt / dur
        if self.alpha < self.target:
            self.alpha = min(self.target, self.alpha + step)
        else:
            self.alpha = max(self.target, self.alpha - step)
        self.update()
        if abs(self.alpha - self.target) < 1e-3:
            self.alpha = self.target; self._timer.stop(); self.update()

    def paintEvent(self, _):
        t0 = time.perf_counter()
        if self.alpha <= 0.001 or not self.regions:
            return
        p = QPainter(self)
        p.setOpacity(self.alpha)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        for r in self.regions:
            if self.mode == "native":
                self._paint_native(p, r)
            else:
                self._paint_ruby(p, r)
        p.end()
        self.paint_ms.append((time.perf_counter() - t0) * 1000)

    def _fit_font(self, r, scale=1.0):
        f = QFont("Microsoft YaHei")
        px = max(7.0, r.font_px * scale)
        f.setPixelSize(int(px)); f.setBold(r.bold)
        fm = QFontMetricsF(f)
        while fm.horizontalAdvance(r.text) > r.rect.width() - 2 and px > 6:
            px -= 1; f.setPixelSize(int(px)); fm = QFontMetricsF(f)
        return f

    def _paint_native(self, p, r):
        rect = r.rect.adjusted(-2, -1, 2, 1)
        if r.grad:
            g = QLinearGradient(rect.topLeft(), rect.topRight())
            g.setColorAt(0, r.grad[0]); g.setColorAt(1, r.grad[1])
            p.fillRect(rect, g)
        else:
            p.fillRect(rect, r.bg)
        p.setPen(QPen(r.fg))
        p.setFont(self._fit_font(r))
        p.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, r.text)

    def _paint_ruby(self, p, r):
        f = self._fit_font(r, scale=0.52)
        fm = QFontMetricsF(f)
        h = fm.height()
        y = r.rect.top() - h - 1
        if y < 0:
            y = r.rect.bottom() + 1
        x = r.rect.left()
        p.setFont(f)
        halo = QColor(255, 255, 255, 235)
        p.setPen(QPen(halo))
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            p.drawText(QPointF(x + dx, y + fm.ascent() + dy), r.text)
        p.setPen(QPen(QColor(26, 115, 232)))
        p.drawText(QPointF(x, y + fm.ascent()), r.text)


# ---------------------------------------------------------------- pipeline
class Engine:
    def __init__(self):
        self.ocr = labkit.WindowsOcr("en-US")
        self.mt = labkit.LocalMt()
        self.cache: dict[str, str] = {}
        cp = EV / "peek_cache.json"
        if cp.exists():
            try:
                self.cache = json.loads(cp.read_text("utf-8"))
            except Exception:
                pass
        scr = QGuiApplication.primaryScreen().geometry()
        self.cap = win32.ScreenCapturer(int(scr.width() * DPR), int(scr.height() * DPR))

    def build(self):
        tim = {}
        t0 = time.perf_counter()
        frame = self.cap.grab(0, 0)
        tim["capture_ms"] = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        lines = self.ocr.recognize_bgra(frame, origin=(0, 0))
        tim["ocr_ms"] = (time.perf_counter() - t0) * 1000
        keep = []
        for ln in lines:
            txt = labkit.clean_text(ln.text, 300)
            if not labkit.looks_meaningful(txt):
                continue
            if labkit.target_lang(txt) == "en":   # 已是中文，跳过
                continue
            if len(txt) < 3:
                continue
            keep.append((txt, ln.rect))
        tim["lines"] = len(keep)
        t0 = time.perf_counter()
        texts = [t for t, _ in keep]
        trans = []
        missing = [t for t in texts if t not in self.cache]
        if missing:
            if not self.mt.load():
                raise RuntimeError(self.mt.error)
            out = self.mt._engine.translate(missing, target="zh")
            for t, v in zip(missing, out):
                self.cache[t] = v
        trans = [self.cache.get(t, t) for t in texts]
        tim["translate_ms"] = (time.perf_counter() - t0) * 1000
        tim["cache_hits"] = len(texts) - len(missing)
        t0 = time.perf_counter()
        regions = []
        for (txt, rect), tr in zip(keep, trans):
            st = extract_style(frame, rect)
            if st is None:
                continue
            x, y, w, h = rect
            regions.append(Region(
                rect=QRectF(x / DPR, y / DPR, w / DPR, h / DPR),
                text=tr, src=txt, fg=st["fg"], bg=st["bg"], grad=st["grad"],
                font_px=st["font_px"] / DPR, bold=st["bold"]))
        tim["style_ms"] = (time.perf_counter() - t0) * 1000
        tim["total_ms"] = sum(tim[k] for k in
                              ("capture_ms", "ocr_ms", "translate_ms", "style_ms"))
        (EV / "peek_cache.json").write_text(
            json.dumps(self.cache, ensure_ascii=False, indent=1), "utf-8")
        return regions, tim


# ---------------------------------------------------------------- capture helpers
def grab_screen(cap):
    arr = cap.grab(0, 0)
    return Image.fromarray(arr[:, :, [2, 1, 0]])


def crop_logical(img, widget):
    g = widget.geometry()
    box = (int(g.x() * DPR), int(g.y() * DPR),
           int((g.x() + g.width()) * DPR), int((g.y() + g.height()) * DPR))
    return img.crop(box)


def send_vk(vk, up=False):
    user32.keybd_event(vk, 0, 0x0002 if up else 0, 0)


# ---------------------------------------------------------------- main
def main():
    global DPR
    auto = "--auto" in sys.argv
    win32.set_dpi_awareness()
    app = QApplication(sys.argv)
    DPR = labkit.dpi_scale()
    demo = DemoTarget()
    if auto or "--demo" in sys.argv:
        demo.show(); demo.raise_()
    mem = Membrane(); mem.show()
    eng = Engine()
    metrics = {"dpr": DPR, "mode": "native"}
    hook_fired = {"v": False}

    # 异步刷新：抓取当前屏幕→OCR→翻译（缓存命中~70ms），完成后淡入。
    result_q: queue.Queue = queue.Queue()
    building = {"v": False}

    def refresh_async(fade=True):
        if building["v"]:
            return
        building["v"] = True

        def work():
            try:
                regions, tim = eng.build()
                result_q.put(("ok", regions, tim, fade))
            except Exception as exc:
                result_q.put(("err", str(exc)))
            finally:
                building["v"] = False

        threading.Thread(target=work, daemon=True, name="peek-build").start()

    def poll_results():
        try:
            while True:
                kind, *rest = result_q.get_nowait()
                if kind == "ok":
                    mem.regions = rest[0]
                    mem.update()
                    if rest[2]:
                        mem.fade_to(1.0)
                else:
                    print("刷新失败:", rest[0])
        except queue.Empty:
            pass

    poll_timer = QTimer(); poll_timer.setInterval(40)
    poll_timer.timeout.connect(poll_results); poll_timer.start()

    def start_peek():
        if auto:
            if mem.regions:
                mem.fade_to(1.0)
        else:
            refresh_async()   # 交互模式：每次按住都抓取当前屏幕

    def end_peek():
        mem.fade_to(0.0)

    def rebuild():
        regions, tim = eng.build()
        mem.regions = regions
        mem.update()
        return tim

    @HOOKPROC
    def hook(nCode, wParam, lParam):
        if nCode >= 0:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            if kb.vkCode == VK_RCONTROL:
                hook_fired["v"] = True
                if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    start_peek()
                elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                    end_peek()
            elif kb.vkCode == VK_F9 and wParam == WM_KEYDOWN:
                if mem.target > 0:
                    end_peek()
                else:
                    start_peek()
            elif kb.vkCode == VK_F8 and wParam == WM_KEYDOWN:
                mem.mode = "ruby" if mem.mode == "native" else "native"
                mem.update()
            elif kb.vkCode == VK_F5 and wParam == WM_KEYDOWN:
                refresh_async()
            elif kb.vkCode == VK_F12 and wParam == WM_KEYDOWN:
                app.quit()
            elif kb.vkCode == VK_ESCAPE and wParam == WM_KEYDOWN and auto:
                app.quit()
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    hh = user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook, None, 0)

    def fg():
        return int(user32.GetForegroundWindow())

    if auto:
        def pump(seconds):
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < seconds:
                app.processEvents()
                time.sleep(0.005)

        def sequence():
            pump(0.2)
            fg_before = fg()
            # 冷启动管线
            tim_cold = rebuild()
            metrics["cold"] = tim_cold
            # 用真实按键驱动 hook（验证 LL 钩子路径）
            send_vk(VK_RCONTROL)
            pump(0.5)
            if not hook_fired["v"]:
                start_peek()
            metrics["ll_hook_fired"] = hook_fired["v"]
            # 等淡入完成
            t0 = time.perf_counter()
            while mem.alpha < 0.99 and time.perf_counter() - t0 < 2:
                app.processEvents(); time.sleep(0.005)
            metrics["fade_in_ms"] = (time.perf_counter() - t0) * 1000
            metrics["fade_frame_ms_avg"] = round(float(np.mean(mem.paint_ms[-40:])), 2) if mem.paint_ms else None
            metrics["fade_frame_ms_max"] = round(float(np.max(mem.paint_ms[-40:])), 2) if mem.paint_ms else None
            metrics["focus_not_stolen"] = (fg() == fg_before)
            # 自排除验证：膜可见时抓屏（affinity ON）应不含膜
            img_excl = grab_screen(eng.cap)
            # 真实合成截图：临时关闭 affinity
            exclude_from_capture(mem._hwnd, False)
            pump(0.12)
            img_native = grab_screen(eng.cap)
            exclude_from_capture(mem._hwnd, True)
            crop_logical(img_native, demo).save(EV / "peek_native.png")
            # 穿透验证
            c = demo.geometry().center()
            pt = wintypes.POINT(int(c.x() * DPR), int(c.y() * DPR))
            under = int(user32.WindowFromPoint(pt) or 0)
            metrics["click_through"] = (under != mem._hwnd and under != 0)
            metrics["window_under_point"] = under
            # ruby 模式
            mem.mode = "ruby"; mem.update(); pump(0.2)
            exclude_from_capture(mem._hwnd, False); pump(0.12)
            img_ruby = grab_screen(eng.cap)
            exclude_from_capture(mem._hwnd, True)
            crop_logical(img_ruby, demo).save(EV / "peek_ruby.png")
            mem.mode = "native"
            # 松开淡出
            send_vk(VK_RCONTROL, True); pump(0.4)
            if mem.target > 0:
                end_peek(); pump(0.4)
            img_after = grab_screen(eng.cap)
            a = np.asarray(crop_logical(img_excl, demo)).astype(int)
            b = np.asarray(crop_logical(img_after, demo)).astype(int)
            metrics["fadeout_residual_diff"] = round(float(np.abs(a - b).mean()), 3)
            # 缓存命中复测
            mem.paint_ms.clear()
            tim_hot = rebuild()
            metrics["hot_cache"] = tim_hot
            # 原始画面证据
            crop_logical(img_excl, demo).save(EV / "peek_original.png")
            (EV / "peek_metrics.json").write_text(
                json.dumps(metrics, ensure_ascii=False, indent=2), "utf-8")
            print(json.dumps(metrics, ensure_ascii=False, indent=2))
            demo.close(); mem.close()
            app.quit()

        def guarded():
            try:
                sequence()
            except Exception:
                import traceback
                traceback.print_exc()
                demo.close(); mem.close(); app.quit()

        QTimer.singleShot(900, guarded)
    else:
        print("翻译膜已启动。按住右Ctrl=译当前屏幕，松开=还原；"
              "F8 切覆盖/行间注；F9 切换；F5 刷新；F12 退出。")
        refresh_async(fade=False)   # 启动预载当前屏幕，不自动淡入

    app.exec()
    if hh:
        user32.UnhookWindowsHookEx(hh)
    eng.ocr.close(); eng.mt.close(); eng.cap.close()


if __name__ == "__main__":
    main()