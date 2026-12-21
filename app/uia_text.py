"""UI Automation 文本层：悬停取词的唯一来源。

设计边界（有意为之）：
  * 只读标准控件。记事本 / Edge / Word / 多数原生应用的正文都通过
    TextPattern 暴露段落，读取成本 0.3–6 ms；
  * 纯像素画面（canvas、游戏、扫描件）没有文本节点，这里**不做 OCR 兜底**，
    由 Lens 框选承担。隐式 OCR 会让「悬停」在任意位置都被触发，噪声大于价值；
  * uiautomation / comtypes 随仓库放在 app/vendor，comtypes 的 UIA 包装模块
    必须在可写目录生成，不能写进 site-packages。
"""
from __future__ import annotations

import ctypes
import re
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
user32.GetAncestor.restype = wintypes.HWND

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACE = re.compile(r"[ \t\u00a0]+")


# ---------------------------------------------------------------- basics
def physical_cursor() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def dpi_scale() -> float:
    from PySide6.QtGui import QGuiApplication
    scr = QGuiApplication.primaryScreen()
    return float(scr.devicePixelRatio()) if scr is not None else 1.0


def screen_at_physical(x: int, y: int):
    """物理坐标落在哪块屏上。

    QGuiApplication.screenAt 只认逻辑坐标；把物理点直接喂给它，在缩放
    >100% 的屏幕上会落到逻辑范围之外返回 None（实测 150% 主屏右下角
    全部 miss），多屏时还会选错屏。这里按各屏 逻辑几何×dpr=物理几何
    的映射逐屏判定。
    """
    from PySide6.QtGui import QGuiApplication
    for scr in QGuiApplication.screens():
        g = scr.geometry()
        d = float(scr.devicePixelRatio() or 1.0)
        if (g.x() * d <= x < (g.x() + g.width()) * d
                and g.y() * d <= y < (g.y() + g.height()) * d):
            return scr
    return QGuiApplication.primaryScreen()


def to_logical(x: int, y: int) -> tuple[int, int]:
    """物理像素 → Qt 逻辑坐标，按点所在屏的缩放换算。

    旧实现一律除主屏 dpr：副屏缩放不同时（混合 DPI）卡片会摆错位置。
    Qt 每块屏的 逻辑原点=物理原点/dpr，故逐屏除自己的 dpr 即全局一致。
    """
    scr = screen_at_physical(x, y)
    s = float(scr.devicePixelRatio() or 1.0) if scr is not None else 1.0
    return int(round(x / s)), int(round(y / s))


def foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def window_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    n = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    buf = ctypes.create_unicode_buffer(max(n + 2, 8))
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, len(buf))
    return buf.value.strip()


def window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    if hwnd:
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def window_at(x: int, y: int) -> int:
    """光标下最上层窗口的顶层 hwnd。"""
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return 0
    root = user32.GetAncestor(wintypes.HWND(hwnd), 2)      # GA_ROOT
    return int(root or hwnd)


def point_pid(x: int, y: int) -> int:
    return window_pid(window_at(x, y))


# ---------------------------------------------------------------- text hygiene
def clean_text(value: str, limit: int = 4000) -> str:
    if not value:
        return ""
    s = value.replace("\x07", " ").replace("\u200b", "").replace("\ufeff", "")
    s = _CTRL.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _SPACE.sub(" ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()[:limit]


def target_lang(text: str) -> str:
    """中文源文 -> 英文，其余 -> 中文。粗粒度但可预期。"""
    cjk = len(_CJK.findall(text))
    letters = sum(1 for ch in text if ch.isalpha())
    return "en" if cjk >= max(2, letters * 0.25) else "zh"


def looks_meaningful(text: str) -> bool:
    s = text.strip()
    if len(s) < 2:
        return False
    return any(ch.isalnum() or _CJK.match(ch) for ch in s)


# ---------------------------------------------------------------- reader
@dataclass
class TextSnapshot:
    text: str
    source: str = "uia"              # uia | name
    app: str = ""
    control: str = ""
    hwnd: int = 0
    point: tuple[int, int] = (0, 0)
    ms: float = 0.0
    detail: str = ""


def configure_comtypes() -> None:
    """comtypes 的 UIA 包装模块：强制走可写目录，并压过 vendor 里的旧副本。

    系统更新改过 UIAutomationCore.dll 的 mtime 后，仓库 vendor 里的旧包装会被
    comtypes 的 _check_version 判过期（ImportError: Typelib different than
    module）。GetModule 本会自动重新生成到 gen_dir（data/comtypes），但 comtypes
    自己的 _my_import 只把 gen_dir 追加在 comtypes.gen.__path__ 末尾，永远先命中
    vendor 里的旧文件。这里把它插到最前，重新生成的那份才会真的生效。
    悬停取词（uiautomation）与事件通道（uia_events）共用这一处。
    """
    try:
        import comtypes.client
        import comtypes.gen as gen_pkg
        gen = DATA / "comtypes"
        gen.mkdir(parents=True, exist_ok=True)
        gen_path = str(gen)
        comtypes.client.gen_dir = gen_path
        path = gen_pkg.__path__
        if gen_path in path:
            if path[0] != gen_path:
                path.remove(gen_path)
                path.insert(0, gen_path)
        else:
            path.insert(0, gen_path)
    except Exception:
        pass


class UiaTextReader:
    """从光标点向上找 7 层控件，读段落 / 行 / Name。

    注意 uiautomation 的 ExpandToEnclosingUnit 默认带 0.5 s 的等待，
    传 waitTime=0 后实测段落读取 0.26–5.5 ms（记事本/Edge/Word）。
    """

    def __init__(self) -> None:
        configure_comtypes()
        import uiautomation as auto
        self.auto = auto
        auto.SetGlobalSearchTimeout(0.35)
        self._warmed = False

    def warm(self) -> None:
        if self._warmed:
            return
        try:
            x, y = physical_cursor()
            self.auto.ControlFromPoint(x, y)
        except Exception:
            pass
        self._warmed = True

    def _range_text(self, element, x: int, y: int) -> tuple[str, str]:
        auto = self.auto
        try:
            pattern = element.GetPattern(auto.PatternId.TextPattern)
        except Exception:
            pattern = None
        if pattern is None:
            return "", ""
        for unit, label in ((auto.TextUnit.Paragraph, "paragraph"),
                            (auto.TextUnit.Line, "line")):
            try:
                r = pattern.RangeFromPoint(x, y)
                if r is None:
                    return "", ""
                r.ExpandToEnclosingUnit(unit, 0)
                txt = clean_text(r.GetText(6000), 4000)
            except Exception:
                txt = ""
            if looks_meaningful(txt):
                return txt, label
        return "", ""

    def read_at(self, x: int, y: int) -> TextSnapshot | None:
        auto = self.auto
        t0 = time.perf_counter()
        try:
            el = auto.ControlFromPoint(x, y)
        except Exception:
            return None
        if el is None:
            return None

        fg = foreground_hwnd()
        app = window_title(fg)
        try:
            ctype = el.ControlTypeName
            cls = el.ClassName or ""
            name = clean_text(el.Name or "", 500)
        except Exception:
            ctype = cls = name = ""

        cur = el
        for _ in range(7):
            if cur is None:
                break
            text, label = self._range_text(cur, x, y)
            if text:
                return TextSnapshot(
                    text=text, source="uia", app=app, control=ctype,
                    hwnd=fg, point=(x, y),
                    ms=(time.perf_counter() - t0) * 1000,
                    detail=f"{ctype}.{cls} · TextPattern.{label}",
                )
            try:
                cur = cur.GetParentControl()
            except Exception:
                cur = None

        # 叶子控件（按钮/链接/菜单项）常把文案放在 Name 里；Pane/Custom 之类
        # 的 Name 往往是整块区域的标题，不是用户指着的字，不用。
        generic = {"PaneControl", "CustomControl", "GroupControl", "WindowControl"}
        if ctype not in generic and looks_meaningful(name):
            return TextSnapshot(
                text=name, source="name", app=app, control=ctype,
                hwnd=fg, point=(x, y), ms=(time.perf_counter() - t0) * 1000,
                detail=f"{ctype}.{cls} · Name",
            )
        return None
