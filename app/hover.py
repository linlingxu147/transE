"""悬停取词翻译：标准控件上的「停 250 ms 即译」。

三条硬边界：
  1. **默认关闭**，用户在托盘或设置里显式开启；关闭时完全不读 UIA；
  2. **只走 UI Automation**，不做 OCR 隐式兜底——纯像素画面（游戏、canvas、
     图片）请用 Ctrl+Alt+Q 框选，否则鼠标停在任意位置都会弹卡；
  3. **不抢焦点**：Qt.Tool + WS_EX_NOACTIVATE，卡片不进任务栏，Esc / 点击
     外部 / 移开光标即收起。

翻译走主应用同一个 TranslateService（缓存、术语、当前引擎），与实时覆盖
和文本页共享结果；引擎还没加载完时最多等 20 s，避免首条悬停掉进词表。
"""
from __future__ import annotations

import ctypes
import html
import os
import threading
import time
from ctypes import wintypes

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from .translate import translate_with_stats
from .uia_text import (
    TextSnapshot, UiaTextReader, looks_meaningful, physical_cursor, point_pid,
    to_logical,
)
from .ui_kit import (
    ACCENT_TEXT, FONT_MONO, FONT_UI, INK, INK_DIM, INK_FAINT, SLIP, SLIP_2,
    SLIP_LINE, SLIP_LINE_SOFT,
)

DWELL_MS = 250
CARD_W = 360
MAX_SOURCE = 420
MAX_TRANSLATION = 2200
OUTSIDE_HIDE_PX = 210

user32 = ctypes.WinDLL("user32", use_last_error=True)
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
VK_LBUTTON = 0x01
VK_ESCAPE = 0x1B


def key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


class DwellTracker:
    """纯状态机：光标停在同一物理像素 ≥ dwell 才放行一次。

    单独拿出来是为了不依赖窗口/COM 就能回归测试（见 tests/test_hover.py）。
    """

    def __init__(self, dwell_ms: int = DWELL_MS) -> None:
        self.dwell = dwell_ms / 1000.0
        self._pos: tuple[int, int] | None = None
        self._since = 0.0
        self._last_cell: tuple[int, int] | None = None

    def reset(self) -> None:
        self._pos = None
        self._since = 0.0
        self._last_cell = None

    def tick(self, x: int, y: int, now: float) -> bool:
        if self._pos != (x, y):
            self._pos = (x, y)
            self._since = now
            return False
        if now - self._since < self.dwell:
            return False
        cell = (x // 6, y // 6)
        if cell == self._last_cell:
            return False
        self._last_cell = cell
        return True


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _rich(text: str) -> str:
    return html.escape(_clip(text, MAX_SOURCE)).replace("\n", "<br>")


class HoverCard(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
            Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedWidth(CARD_W)
        self._translation = ""
        self._source = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        frame = QFrame(self)
        frame.setObjectName("card")
        outer.addWidget(frame)
        box = QVBoxLayout(frame)
        box.setContentsMargins(18, 15, 18, 14)
        box.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        kicker = QLabel("悬停取词")
        kicker.setObjectName("kicker")
        badge = QLabel("UIA")
        badge.setObjectName("badge")
        head.addWidget(kicker)
        head.addWidget(badge)
        head.addStretch(1)
        self.close_btn = QPushButton("×")
        self.close_btn.setObjectName("close")
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)
        head.addWidget(self.close_btn)
        box.addLayout(head)

        self.app_lb = QLabel("")
        self.app_lb.setObjectName("app")
        box.addWidget(self.app_lb)

        cap = QLabel("原文")
        cap.setObjectName("caption")
        box.addWidget(cap)
        self.src_lb = QLabel("")
        self.src_lb.setObjectName("source")
        self.src_lb.setWordWrap(True)
        self.src_lb.setTextFormat(Qt.RichText)
        box.addWidget(self.src_lb)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        box.addWidget(divider)

        cap2 = QLabel("译文")
        cap2.setObjectName("caption")
        box.addWidget(cap2)
        self.dst_lb = QLabel("")
        self.dst_lb.setObjectName("translation")
        self.dst_lb.setWordWrap(True)
        self.dst_lb.setTextFormat(Qt.RichText)
        self.dst_lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.dst_lb)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.meta_lb = QLabel("")
        self.meta_lb.setObjectName("meta")
        self.meta_lb.setWordWrap(True)
        foot.addWidget(self.meta_lb, 1)
        self.copy_btn = QPushButton("复制")
        self.copy_btn.setObjectName("ghost")
        self.copy_btn.setCursor(Qt.PointingHandCursor)
        self.copy_btn.clicked.connect(self._copy)
        foot.addWidget(self.copy_btn)
        box.addLayout(foot)

        self.setStyleSheet(f"""
            QFrame#card {{
                background: {SLIP};
                border: 1px solid {SLIP_LINE};
                border-radius: 12px;
            }}
            QLabel {{ background: transparent; color: {INK};
                      font-family: "{FONT_UI}"; }}
            QLabel#kicker {{ color: {INK_FAINT}; font-size: 10px;
                             font-weight: 600; letter-spacing: 2px; }}
            QLabel#badge {{ color: {INK_DIM}; font-size: 10px;
                            font-family: "{FONT_MONO}";
                            border: 1px solid {SLIP_LINE}; border-radius: 4px;
                            padding: 1px 5px; }}
            QLabel#app {{ color: {INK_FAINT}; font-size: 11px; }}
            QLabel#caption {{ color: {INK_FAINT}; font-size: 10px;
                              letter-spacing: 1px; }}
            QLabel#source {{ color: {INK_DIM}; font-size: 12px; }}
            QLabel#translation {{ color: {INK}; font-size: 15px; }}
            QLabel#meta {{ color: {INK_FAINT}; font-size: 10px;
                           font-family: "{FONT_MONO}"; }}
            QPushButton#ghost {{
                background: {SLIP_2}; color: {INK_DIM};
                border: 1px solid {SLIP_LINE}; border-radius: 6px;
                font-size: 11px; padding: 3px 9px;
            }}
            QPushButton#ghost:hover {{ color: {INK}; border-color: {INK_DIM}; }}
            QPushButton#ghost:disabled {{ color: {INK_FAINT}; }}
            QPushButton#close {{
                background: transparent; color: {INK_FAINT};
                border: none; font-size: 18px; padding: 0;
            }}
            QPushButton#close:hover {{ color: {INK}; }}
            QFrame#divider {{ background: {SLIP_LINE_SOFT}; border: none; }}
        """)

    # ---------------------------------------------------------------- content
    def show_snapshot(self, snap: TextSnapshot) -> None:
        self._source = snap.text
        self._translation = ""
        self.app_lb.setText(_clip(snap.app or "桌面", 70))
        self.src_lb.setText(_rich(snap.text))
        self.dst_lb.setText(
            f"<span style='color:{INK_FAINT}'>正在翻译…</span>")
        self.meta_lb.setText(
            f"读取 {snap.ms:.1f} ms · {snap.detail} · 纯图像请用框选")
        self.copy_btn.setEnabled(False)
        self._refit()

    def set_translation(self, text: str, meta: str,
                        failed: bool = False) -> None:
        self._translation = text
        color = ACCENT_TEXT if failed else INK
        self.dst_lb.setText(
            f"<div style='line-height:148%; color:{color}'>"
            f"{html.escape(text)}</div>")
        self.meta_lb.setText(meta)
        self.copy_btn.setEnabled(bool(text) and not failed)
        self._refit()

    def _copy(self) -> None:
        body = self._translation or self._source
        if not body:
            return
        QGuiApplication.clipboard().setText(body)
        self.copy_btn.setText("已复制")
        # 带接收者上下文：卡片若先被销毁，回调自动作废，不会打到已删除的 C++ 对象
        QTimer.singleShot(1100, self.copy_btn,
                          lambda: self.copy_btn.setText("复制"))

    # ---------------------------------------------------------------- layout
    def _refit(self) -> None:
        self.layout().activate()
        self.adjustSize()
        if self.isVisible():
            self._place_at_anchor()

    def _place_at_anchor(self) -> None:
        anchor = getattr(self, "_anchor_phys", None)
        if not anchor:
            return
        lx, ly = to_logical(*anchor)
        scr = self.screen() or QGuiApplication.primaryScreen()
        avail = scr.availableGeometry()
        w, h = self.width(), self.height()
        x = lx + 22
        y = ly + 24
        if x + w > avail.right():
            x = lx - w - 16
        if y + h > avail.bottom():
            y = ly - h - 18
        x = max(avail.left() + 6, min(x, avail.right() - w - 6))
        y = max(avail.top() + 6, min(y, avail.bottom() - h - 6))
        self.move(QPoint(x, y))

    def place_near(self, physical_xy: tuple[int, int]) -> None:
        self._anchor_phys = physical_xy
        self._place_at_anchor()

    def physical_rect(self) -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        user32.GetWindowRect(wintypes.HWND(int(self.winId())),
                             ctypes.byref(rect))
        return (rect.left, rect.top, rect.right - rect.left,
                rect.bottom - rect.top)

    def show_noactivate(self) -> None:
        self.show()
        self.raise_()
        try:
            hwnd = int(self.winId())
            style = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
            user32.SetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE,
                                  style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            user32.SetWindowPos(wintypes.HWND(hwnd), 0, 0, 0, 0, 0,
                                0x0020 | 0x0002 | 0x0001 | 0x0004)
        except Exception:
            pass
        self._place_at_anchor()


class Hover(QObject):
    """启用后每 55 ms 采样一次光标；停顿 ≥250 ms 交工作线程读 UIA 并翻译。

    读取与翻译各一条常驻线程、只保留最新任务：慢应用读一次 UIA 要 350 ms，
    放界面线程会卡界面；每次悬停新开线程则会无限堆积。
    """

    translation_ready = Signal(int, str, str, bool)
    snapshot_ready = Signal(int, int, object)      # x, y, TextSnapshot | None

    def __init__(self, service, engine_manager, get_target) -> None:
        super().__init__()
        self.service = service
        self.mgr = engine_manager
        self.get_target = get_target
        self.enabled = False
        self.card = HoverCard()
        self.card.hide()
        self.reader: UiaTextReader | None = None
        self._tracker = DwellTracker()
        self._req = 0
        self._last_text = ""
        self._last_trigger = (0, 0)
        self._anchor = (0, 0)
        self._click_armed = False

        self._stop = threading.Event()
        self._read_job: tuple[int, int] | None = None
        self._read_lock = threading.Lock()
        self._read_event = threading.Event()
        self._read_thread: threading.Thread | None = None
        self._mt_job: tuple | None = None
        self._mt_lock = threading.Lock()
        self._mt_event = threading.Event()
        self._mt_thread: threading.Thread | None = None

        self.translation_ready.connect(self._on_translation)
        self.snapshot_ready.connect(self._on_snapshot)
        self.timer = QTimer(self)
        self.timer.setInterval(55)
        self.timer.timeout.connect(self._tick)
        # 不在构造时启动：关闭时不该有 18 Hz 的空转

    # ---------------------------------------------------------------- state
    def set_enabled(self, on: bool) -> None:
        on = bool(on)
        if on == self.enabled:
            return
        self.enabled = on
        self._tracker.reset()
        self._req += 1
        if not on:
            self.timer.stop()
            self.card.hide()
            return
        if self.reader is None:
            # 首次开启才引入 UIA（comtypes 包装生成约 0.2 s），不拖慢启动。
            # 只做导入与超时配置；COM 对象留给读取线程自己创建（见 _read_loop），
            # 保证 UIA 客户端与所有调用同公寓。
            self.reader = UiaTextReader()
        self._ensure_workers()
        self.timer.start()

    def _ensure_workers(self) -> None:
        if self._stop.is_set():
            self._stop.clear()
        if self._read_thread is None or not self._read_thread.is_alive():
            self._read_thread = threading.Thread(
                target=self._read_loop, daemon=True, name="hover-uia")
            self._read_thread.start()
        if self._mt_thread is None or not self._mt_thread.is_alive():
            self._mt_thread = threading.Thread(
                target=self._mt_loop, daemon=True, name="hover-mt")
            self._mt_thread.start()

    # ---------------------------------------------------------------- loop
    def _tick(self) -> None:
        if not self.enabled:
            return
        x, y = physical_cursor()
        now = time.monotonic()

        if self.card.isVisible():
            if key_down(VK_ESCAPE):
                self.card.hide()
                return
            if key_down(VK_LBUTTON):
                self._click_armed = True
            elif self._click_armed:
                self._click_armed = False
                if not self._inside_card(x, y):
                    self.card.hide()
                    return
            ax, ay = self._anchor
            if (not self._inside_card(x, y) and
                    (abs(x - ax) > OUTSIDE_HIDE_PX or
                     abs(y - ay) > OUTSIDE_HIDE_PX)):
                self.card.hide()

        if self._inside_card(x, y):
            self._tracker.reset()
            return
        if self._tracker.tick(x, y, now):
            self._inspect(x, y)

    def _inside_card(self, x: int, y: int) -> bool:
        if not self.card.isVisible():
            return False
        try:
            cx, cy, cw, ch = self.card.physical_rect()
        except Exception:
            return False
        return cx <= x < cx + cw and cy <= y < cy + ch

    def _inspect(self, x: int, y: int) -> None:
        if point_pid(x, y) == os.getpid():
            return                      # 不读 transE 自己的窗口
        # 只留最新一条：上一条还在读时不排队，读完直接读最新位置
        with self._read_lock:
            self._read_job = (x, y)
        self._read_event.set()

    def _read_loop(self) -> None:
        # uiautomation 的契约：每个使用控件/模式的线程必须先在本线程初始化
        # COM（InitializeUIAutomationInCurrentThread），且不能跨线程复用别的
        # 线程创建的控件。warm() 也放在这里：首次 ControlFromPoint 创建的
        # IUIAutomation 客户端落在本线程公寓，后续读取全部同线程同公寓。
        auto = None
        try:
            import uiautomation as auto_mod
            auto = auto_mod
            auto.InitializeUIAutomationInCurrentThread()
        except Exception:
            auto = None
        try:
            try:
                if self.reader is not None:
                    self.reader.warm()
            except Exception:
                pass            # warm 只是热身，失败不该拖死整条读取线程
            while not self._stop.is_set():
                try:
                    self._read_event.wait(0.4)
                    self._read_event.clear()
                    with self._read_lock:
                        job, self._read_job = self._read_job, None
                    if job is None or self._stop.is_set():
                        continue
                    x, y = job
                    try:
                        snap = self.reader.read_at(x, y) if self.reader else None
                    except Exception:
                        snap = None
                    self.snapshot_ready.emit(x, y, snap)
                except Exception:
                    # 单次读取/派发出问题不能让线程退出：线程一旦死掉就没有
                    # 任何人会重启它（_ensure_workers 只在 set_enabled(True)
                    # 里调用），悬停会永久失效、用户只能关了再开
                    continue
        except Exception:
            # 兜底：连循环本身都没进去（例如 wait 被异常打断）也不许静默退出
            pass
        finally:
            if auto is not None:
                try:
                    auto.UninitializeUIAutomationInCurrentThread()
                except Exception:
                    pass

    def _on_snapshot(self, x: int, y: int, snap) -> None:
        if not self.enabled:
            return
        if snap is None or not looks_meaningful(snap.text):
            return                      # 没有文本节点：不 OCR，交给 Lens
        # 慢应用读一次 UIA 可能要几百毫秒，期间光标早已移开：
        # 旧位置的快照不该再弹卡（噪声大于价值）。
        cx, cy = physical_cursor()
        if abs(cx - x) > 60 or abs(cy - y) > 60:
            return
        if (snap.text == self._last_text and
                abs(x - self._last_trigger[0]) < 80 and
                abs(y - self._last_trigger[1]) < 30):
            return
        self._last_text = snap.text
        self._last_trigger = (x, y)
        self._anchor = (x, y)

        self._req += 1
        req = self._req
        self.card.place_near(self._anchor)
        self.card.show_snapshot(snap)
        self.card.show_noactivate()

        with self._mt_lock:
            self._mt_job = (req, _clip(snap.text, MAX_TRANSLATION),
                            self.get_target() or "zh", snap.ms)
        self._mt_event.set()

    def _mt_loop(self) -> None:
        while not self._stop.is_set():
            self._mt_event.wait(0.4)
            self._mt_event.clear()
            with self._mt_lock:
                job, self._mt_job = self._mt_job, None
            if job is None or self._stop.is_set():
                continue
            req, text, target, ms = job
            svc, mgr = self.service, self.mgr
            # 引擎还在加载就等一会儿；只问管理器，不跨线程读 svc.primary
            deadline = time.time() + 20
            while getattr(mgr, "busy", False) and time.time() < deadline:
                time.sleep(0.1)
            try:
                out, info = translate_with_stats(svc, [text], target)
                body = (out[0] if out else "").strip() or text
                engine = str(info.get("engine", "") or "-").replace(
                    "local:", "").replace("glossary+", "词表+")
                if engine == "cache":
                    engine = "缓存"
                if engine.startswith("skip:"):
                    engine = "已是目标语言"
                meta = (f"读取 {ms:.0f} ms · {engine} · "
                        f"{float(info.get('ms', 0.0) or 0.0):.0f} ms")
                self.translation_ready.emit(req, body, meta, False)
            except Exception as exc:
                self.translation_ready.emit(
                    req, f"翻译失败：{type(exc).__name__}: {exc}",
                    f"读取 {ms:.0f} ms · 可复制原文", True)

    def _on_translation(self, req: int, text: str, meta: str,
                        failed: bool) -> None:
        if req != self._req or not self.enabled or not self.card.isVisible():
            return
        self.card.set_translation(text, meta, failed=failed)

    def shutdown(self) -> None:
        self.timer.stop()
        self.enabled = False
        self._stop.set()
        self._read_event.set()
        self._mt_event.set()
        for t in (self._read_thread, self._mt_thread):
            if t is not None and t.is_alive():
                t.join(timeout=1.0)
        try:
            self.card.close()
        except Exception:
            pass
