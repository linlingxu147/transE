r"""Hoverling — hover any text on screen, read it without a screenshot.

The experiment: for accessible apps the words already exist as text.  Read
them through UI Automation (Word, Notepad, Edge with renderer accessibility,
Electron/Qoder...) and translate locally with Hy-MT3.  For surfaces that hide
their tree, fall back to Windows.Media.Ocr on a 1000x150 band around the
cursor.  A no-activate card shows source, translation, and an optional local
Qwen explanation; no foreground change, no overlay residue.

Run:
    set PYTHONPATH=lab\vendor
    .venv\Scripts\python.exe lab\hoverling.py

Hotkey: Ctrl+Alt+H toggles hover.  Tray icon has the same switch and Quit.
"""
from __future__ import annotations

import ctypes
import html
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

LAB = Path(__file__).resolve().parent
ROOT = LAB.parent
for p in (str(LAB), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import win32  # noqa: E402

win32.set_dpi_awareness()

from PySide6.QtCore import (  # noqa: E402
    QAbstractNativeEventFilter, QObject, QPoint, QRect, Qt, QTimer, Signal,
)
from PySide6.QtGui import (  # noqa: E402
    QAction, QColor, QFont, QGuiApplication, QIcon, QPainter, QPen, QPixmap,
)
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)

import labkit  # noqa: E402

CANVAS = "#0D0F13"
WORLD = "#151920"
WORLD_2 = "#1C2129"
LINE = "#2A313D"
INK = "#E4E8EF"
INK_DIM = "#8B94A3"
INK_FAINT = "#5E6673"
ACCENT = "#CE4A32"
ACCENT_HI = "#E2836A"
FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

CARD_W = 448
MAX_SOURCE = 280
MAX_TRANSLATION = 900

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080


def _clip(value: str, limit: int) -> str:
    value = (value or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + " …"


def _rich(value: str) -> str:
    return "<div style='line-height:148%'>" + html.escape(value).replace(
        "\n", "<br>") + "</div>"


class HoverCard(QWidget):
    explain_requested = Signal()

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
        self._explaining = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        self.frame = QFrame(self)
        self.frame.setObjectName("card")
        outer.addWidget(self.frame)
        box = QVBoxLayout(self.frame)
        box.setContentsMargins(18, 15, 18, 14)
        box.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.kicker = QLabel("HOVERLING")
        self.kicker.setObjectName("kicker")
        self.badge = QLabel("UIA")
        self.badge.setObjectName("badge")
        head.addWidget(self.kicker)
        head.addWidget(self.badge)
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

        self.src_cap = QLabel("原文")
        self.src_cap.setObjectName("caption")
        box.addWidget(self.src_cap)
        self.src_lb = QLabel("")
        self.src_lb.setObjectName("source")
        self.src_lb.setWordWrap(True)
        self.src_lb.setTextFormat(Qt.RichText)
        box.addWidget(self.src_lb)

        self.divider = QFrame()
        self.divider.setObjectName("divider")
        self.divider.setFixedHeight(1)
        box.addWidget(self.divider)

        self.dst_cap = QLabel("译文")
        self.dst_cap.setObjectName("caption")
        box.addWidget(self.dst_cap)
        self.dst_lb = QLabel("")
        self.dst_lb.setObjectName("translation")
        self.dst_lb.setWordWrap(True)
        self.dst_lb.setTextFormat(Qt.RichText)
        self.dst_lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.dst_lb)

        self.explain_divider = QFrame()
        self.explain_divider.setObjectName("divider")
        self.explain_divider.setFixedHeight(1)
        box.addWidget(self.explain_divider)
        self.explain_cap = QLabel("本地解释 · Qwen2.5-1.5B")
        self.explain_cap.setObjectName("caption")
        box.addWidget(self.explain_cap)
        self.explain_lb = QLabel("")
        self.explain_lb.setObjectName("explain")
        self.explain_lb.setWordWrap(True)
        self.explain_lb.setTextFormat(Qt.RichText)
        box.addWidget(self.explain_lb)
        self.explain_divider.hide()
        self.explain_cap.hide()
        self.explain_lb.hide()

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.meta_lb = QLabel("")
        self.meta_lb.setObjectName("meta")
        foot.addWidget(self.meta_lb, 1)
        self.explain_btn = QPushButton("解释")
        self.explain_btn.setObjectName("ghost")
        self.explain_btn.setCursor(Qt.PointingHandCursor)
        self.explain_btn.clicked.connect(self._ask_explain)
        foot.addWidget(self.explain_btn)
        self.copy_btn = QPushButton("复制")
        self.copy_btn.setObjectName("ghost")
        self.copy_btn.setCursor(Qt.PointingHandCursor)
        self.copy_btn.clicked.connect(self._copy)
        foot.addWidget(self.copy_btn)
        box.addLayout(foot)

        self.setStyleSheet(f"""
            QFrame#card {{
                background: {WORLD};
                border: 1px solid {LINE};
                border-radius: 12px;
            }}
            QLabel {{ background: transparent; color: {INK};
                      font-family: "{FONT_UI}"; }}
            QLabel#kicker {{ color: {ACCENT_HI}; font-size: 10px;
                             font-weight: 600; letter-spacing: 2px; }}
            QLabel#badge {{ color: {INK_DIM}; font-size: 10px;
                            font-family: "{FONT_MONO}";
                            border: 1px solid {LINE}; border-radius: 4px;
                            padding: 1px 5px; }}
            QLabel#app {{ color: {INK_FAINT}; font-size: 11px; }}
            QLabel#caption {{ color: {INK_FAINT}; font-size: 10px;
                              letter-spacing: 1px; }}
            QLabel#source {{ color: {INK_DIM}; font-size: 12px; }}
            QLabel#translation {{ color: {INK}; font-size: 15px; }}
            QLabel#explain {{ color: #C9D1DE; font-size: 12px; }}
            QLabel#meta {{ color: {INK_FAINT}; font-size: 10px;
                           font-family: "{FONT_MONO}"; }}
            QPushButton#ghost {{
                background: {WORLD_2}; color: {INK_DIM};
                border: 1px solid {LINE}; border-radius: 5px;
                font-size: 11px; padding: 3px 9px;
            }}
            QPushButton#ghost:hover {{ color: {INK}; border-color: {INK_FAINT}; }}
            QPushButton#close {{
                background: transparent; color: {INK_FAINT};
                border: none; font-size: 18px; padding: 0;
            }}
            QPushButton#close:hover {{ color: {INK}; }}
            QFrame#divider {{ background: {LINE}; border: none; }}
        """)

    # ---------------------------------------------------------------- content
    def show_snapshot(self, snap: labkit.TextSnapshot) -> None:
        self._source = snap.text
        self._translation = ""
        self._explaining = False
        self.badge.setText("OCR" if snap.source == "ocr" else
                           ("NAME" if snap.source == "name" else "UIA"))
        self.app_lb.setText(_clip(snap.app or "桌面", 70))
        self.src_lb.setText(_rich(_clip(snap.text, MAX_SOURCE)))
        self.dst_lb.setText(f"<span style='color:{INK_FAINT}'>正在翻译…</span>")
        self.meta_lb.setText(f"读取 {snap.ms:.1f} ms · {snap.detail}")
        self.explain_divider.hide()
        self.explain_cap.hide()
        self.explain_lb.hide()
        self.copy_btn.setEnabled(False)
        self.explain_btn.setEnabled(True)
        self._refit()

    def set_translation(self, text: str, meta: str, failed: bool = False) -> None:
        self._translation = text
        color = ACCENT_HI if failed else INK
        self.dst_lb.setText(
            f"<div style='line-height:148%; color:{color}'>{html.escape(text)}</div>")
        self.meta_lb.setText(meta)
        self.copy_btn.setEnabled(bool(text) and not failed)
        self._refit()

    def set_explaining(self) -> None:
        self._explaining = True
        self.explain_divider.show()
        self.explain_cap.show()
        self.explain_lb.show()
        self.explain_lb.setText(f"<span style='color:{INK_FAINT}'>本地模型推理中…</span>")
        self.explain_btn.setEnabled(False)
        self._refit()

    def set_explanation(self, text: str, meta: str, failed: bool = False) -> None:
        self._explaining = False
        self.explain_divider.show()
        self.explain_cap.show()
        self.explain_lb.show()
        color = ACCENT_HI if failed else "#C9D1DE"
        self.explain_lb.setText(
            f"<div style='line-height:145%; color:{color}'>{html.escape(text)}</div>")
        self.meta_lb.setText(meta)
        self.explain_btn.setEnabled(True)
        self._refit()

    def _ask_explain(self) -> None:
        if not self._source:
            return
        self.explain_requested.emit()

    def _copy(self) -> None:
        if not self._translation:
            return
        QGuiApplication.clipboard().setText(self._translation)
        self.copy_btn.setText("已复制")
        QTimer.singleShot(1100, lambda: self.copy_btn.setText("复制"))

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
        lx, ly = labkit.to_logical(*anchor)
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
        ctypes.windll.user32.GetWindowRect(wintypes.HWND(int(self.winId())),
                                           ctypes.byref(rect))
        return (rect.left, rect.top, rect.right - rect.left,
                rect.bottom - rect.top)

    def show_noactivate(self) -> None:
        self.show()
        self.raise_()
        try:
            u = ctypes.windll.user32
            hwnd = int(self.winId())
            style = u.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
            u.SetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE,
                             style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            u.SetWindowPos(wintypes.HWND(hwnd), 0, 0, 0, 0, 0,
                           0x0020 | 0x0002 | 0x0001 | 0x0004)
        except Exception:
            pass
        self._place_at_anchor()


class HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callback) -> None:
        super().__init__()
        self.callback = callback

    def nativeEventFilter(self, event_type, message):
        try:
            if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    self.callback(int(msg.wParam))
        except Exception:
            pass
        return False, 0


class Hoverling(QObject):
    translation_ready = Signal(int, str, str, float, str)
    explanation_ready = Signal(int, str, float, str)

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self.enabled = True
        self.reader = labkit.UIATextReader()
        self.reader.warm()
        self.ocr = labkit.WindowsOcr("en-US")
        self.crop = labkit.ScreenCrop(1100, 170)
        self.mt = labkit.LocalMt()
        self.qwen = labkit.QwenServer(port=18082)
        self.card = HoverCard()
        self.card.explain_requested.connect(self.explain)
        self.card.hide()

        self.snapshot: labkit.TextSnapshot | None = None
        self.anchor = (0, 0)
        self._still_since = time.monotonic()
        self._last_cursor = labkit.physical_cursor()
        self._last_key = None
        self._req = 0
        self._explain_req = 0
        self._last_text = ""
        self._last_trigger = (0, 0)
        self._mt_ready = False

        self.translation_ready.connect(self._on_translation)
        self.explanation_ready.connect(self._on_explanation)

        self.timer = QTimer(self)
        self.timer.setInterval(55)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        threading.Thread(target=self._preload, daemon=True,
                         name="mt-preload").start()

    def _preload(self) -> None:
        self._mt_ready = self.mt.load()

    # ---------------------------------------------------------------- cursor
    def _tick(self) -> None:
        if not self.enabled:
            return
        x, y = labkit.physical_cursor()
        now = time.monotonic()
        if x != self._last_cursor[0] or y != self._last_cursor[1]:
            self._last_cursor = (x, y)
            self._still_since = now
            if self.card.isVisible():
                ax, ay = self.anchor
                if abs(x - ax) > 210 or abs(y - ay) > 210:
                    if not self._inside_card(x, y):
                        self.card.hide()
            return

        if self._inside_card(x, y):
            return
        if now - self._still_since < 0.28:
            return
        key = (x // 6, y // 6, labkit.foreground_hwnd())
        if key == self._last_key:
            return
        self._last_key = key
        self._inspect(x, y)

    def _inside_card(self, x: int, y: int) -> bool:
        if not self.card.isVisible():
            return False
        cx, cy, cw, ch = self.card.physical_rect()
        return cx <= x < cx + cw and cy <= y < cy + ch

    def _inspect(self, x: int, y: int) -> None:
        if labkit.window_pid(labkit.foreground_hwnd()) == os.getpid():
            return
        try:
            snap = self.reader.read_at(x, y)
        except Exception:
            snap = None
        # A canvas/image exposes only an alt label through UIA.  That label
        # describes the picture; it is not the text the user is pointing at.
        if (snap is not None and snap.source == "name" and
                snap.control in ("ImageControl", "CustomControl", "PaneControl",
                                 "GroupControl")):
            try:
                ocr_snap = labkit.ocr_at(self.ocr, self.crop, x, y)
                if ocr_snap is not None:
                    snap = ocr_snap
            except Exception:
                pass
        if snap is None or len(snap.text.strip()) < 2:
            try:
                snap = labkit.ocr_at(self.ocr, self.crop, x, y)
            except Exception as exc:
                snap = labkit.TextSnapshot(
                    text=f"OCR 失败: {exc}", source="ocr",
                    app=labkit.window_title(labkit.foreground_hwnd()),
                    point=(x, y), ms=0.0, detail="Windows OCR error")
        if snap is None or not labkit.looks_meaningful(snap.text):
            return
        if (snap.text == self._last_text and
                abs(x - self._last_trigger[0]) < 80 and
                abs(y - self._last_trigger[1]) < 30):
            return
        self._last_text = snap.text
        self._last_trigger = (x, y)
        self.snapshot = snap
        self.anchor = (x, y)
        self._req += 1
        req = self._req
        self.card.place_near(self.anchor)
        self.card.show_snapshot(snap)
        self.card.show_noactivate()

        target = labkit.target_lang(snap.text)
        text = _clip(snap.text, MAX_TRANSLATION)
        boot = "" if self._mt_ready else " · 引擎启动中"
        self.card.meta_lb.setText(
            f"读取 {snap.ms:.1f} ms · 翻译中{boot}")

        def work() -> None:
            try:
                out, name, ms = self.mt.translate(text, target)
                self.translation_ready.emit(req, out, name, ms, "")
            except Exception as exc:
                self.translation_ready.emit(req, "", "", 0.0,
                                            f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    # ---------------------------------------------------------------- results
    def _on_translation(self, req: int, text: str, name: str,
                        ms: float, error: str) -> None:
        if req != self._req or self.snapshot is None:
            return
        if error:
            self.card.set_translation(f"翻译失败：{error}",
                                      "可复制原文，稍后重试", failed=True)
            return
        self._mt_ready = True
        meta = (f"{name} · {ms:.0f} ms · {self.snapshot.source.upper()} "
                f"{self.snapshot.ms:.1f} ms")
        self.card.set_translation(text or "（空）", meta)

    def explain(self) -> None:
        snap = self.snapshot
        if not snap:
            return
        self._explain_req += 1
        req = self._explain_req
        self.card.set_explaining()
        text = _clip(snap.text, 2400)
        system = ("你是屏幕理解助手。只根据用户给出的文字作答，用简体中文，"
                  "3-6 句，先给结论，再指出关键数字/名词。不要编造看不见的内容。")
        user = "解释这段屏幕文字，告诉我它真正想表达什么：\n\n" + text

        def work() -> None:
            try:
                out, ms = self.qwen.chat(system, user, max_tokens=260)
                self.explanation_ready.emit(req, out, ms, "")
            except Exception as exc:
                self.explanation_ready.emit(req, "", 0.0,
                                            f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_explanation(self, req: int, text: str, ms: float, error: str) -> None:
        if req != self._explain_req:
            return
        if error:
            self.card.set_explanation(f"本地模型不可用：{error}",
                                      "已保留翻译", failed=True)
            return
        self.card.set_explanation(text, f"Qwen2.5-1.5B · 本地 · {ms:.0f} ms")

    # ---------------------------------------------------------------- control
    def toggle(self) -> None:
        self.enabled = not self.enabled
        if not self.enabled:
            self.card.hide()
        self.show_status()
        self.tray.showMessage(
            "Hoverling", "悬停翻译已开启" if self.enabled else "悬停翻译已暂停",
            QSystemTrayIcon.Information, 1300)

    def show_status(self) -> None:
        if self.tray:
            self.tray.setToolTip(
                f"Hoverling · {'悬停即译' if self.enabled else '已暂停'}\n"
                "Ctrl+Alt+H 开关")
        self.toggle_action.setText("暂停悬停翻译" if self.enabled else "开启悬停翻译")

    def build_tray(self) -> None:
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(WORLD_2))
        p.setPen(QPen(QColor(LINE), 3))
        p.drawEllipse(4, 4, 56, 56)
        p.setPen(QPen(QColor(ACCENT), 7, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(19, 22, 45, 42)
        p.setBrush(QColor(INK))
        p.setPen(Qt.NoPen)
        p.drawEllipse(27, 27, 10, 10)
        p.end()
        self.icon = QIcon(pm)
        self.app.setWindowIcon(self.icon)
        self.tray = QSystemTrayIcon(self.icon, self)
        menu = QMenu()
        title = QAction("Hoverling · 文本层", menu)
        title.setEnabled(False)
        menu.addAction(title)
        menu.addSeparator()
        self.toggle_action = QAction("暂停悬停翻译", menu)
        self.toggle_action.triggered.connect(self.toggle)
        menu.addAction(self.toggle_action)
        demo = QAction("显示示例卡片", menu)
        demo.triggered.connect(self.demo)
        menu.addAction(demo)
        menu.addSeparator()
        quit_action = QAction("退出", menu)
        quit_action.triggered.connect(self.app.quit)
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.demo() if reason == QSystemTrayIcon.Trigger else None)
        self.tray.show()
        self.show_status()

    def demo(self) -> None:
        text = ("The result is a different interaction: hover any sentence and "
                "the translation arrives in a few milliseconds, at the exact "
                "cursor position, with no freeze, no region selection, and no "
                "visual residue left on the screen.")
        snap = labkit.TextSnapshot(
            text=text, source="uia", app="transE Lab · UIA Hover Demo",
            control="TextControl", point=(880, 620), ms=0.8,
            detail="TextControl · TextPattern.paragraph")
        self.snapshot = snap
        self._req += 1
        req = self._req
        self.anchor = (880, 620)
        self.card.place_near(self.anchor)
        self.card.show_snapshot(snap)
        self.card.show_noactivate()

        def work() -> None:
            try:
                out, name, ms = self.mt.translate(text, "zh")
                self.translation_ready.emit(req, out, name, ms, "")
            except Exception as exc:
                self.translation_ready.emit(req, "", "", 0.0, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def close(self) -> None:
        try:
            self.timer.stop()
            self.card.close()
            if getattr(self, "tray", None):
                self.tray.hide()
            ctypes.windll.user32.UnregisterHotKey(None, 1)
            self.mt.close()
            self.qwen.close()
            self.ocr.close()
            self.crop.close()
        except Exception:
            pass


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Hoverling")
    app.setQuitOnLastWindowClosed(False)

    from app.instance import SingleInstance
    guard = SingleInstance("transE-lab-hoverling")
    if not guard.try_start():
        return 0

    hover = Hoverling(app)
    hover.tray = None
    hover.build_tray()
    hover.app.aboutToQuit.connect(hover.close)

    hotkeys = HotkeyFilter(lambda hid: hover.toggle() if hid == 1 else None)
    app.installNativeEventFilter(hotkeys)
    ok = ctypes.windll.user32.RegisterHotKey(
        None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x48)
    hover.tray.setToolTip(
        (f"Hoverling · 悬停即译\nCtrl+Alt+H 开关" if ok else
         "Hoverling · 悬停即译\n热键被占用，请用托盘开关"))
    hover.tray.showMessage(
        "Hoverling 已就绪",
        "把鼠标停在任意文字上约 0.3 秒；Ctrl+Alt+H 可暂停。" if ok else
        "热键 Ctrl+Alt+H 被占用；请使用托盘菜单。",
        QSystemTrayIcon.Information, 2800)
    print("hoverling ready; hotkey", ok, flush=True)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
