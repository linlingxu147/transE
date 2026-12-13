"""Lab shared plumbing: physical cursor, UIA text plane, native OCR, local LLM.

This module is intentionally self-contained and lives outside ``app/``.  It may
import the shipping project for capture/model helpers, but never patches it.
The only third-party packages it needs are vendored under ``lab/vendor``:

    uiautomation, comtypes                     (UI Automation text)
    winrt-*                                    (Windows.Media.Ocr)

Run with ``PYTHONPATH=lab/vendor``.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAB = Path(__file__).resolve().parent
VENDOR = LAB / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACE = re.compile(r"[ \t\u00a0]+")


# ---------------------------------------------------------------- basics
def physical_cursor() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def dpi_scale() -> float:
    """Logical Qt units -> physical screen pixels (single-monitor labs)."""
    from PySide6.QtGui import QGuiApplication
    scr = QGuiApplication.primaryScreen()
    return float(scr.devicePixelRatio()) if scr is not None else 1.0


def to_logical(x: int, y: int) -> tuple[int, int]:
    s = dpi_scale()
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


def rss_mb() -> float:
    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]
    psapi = ctypes.WinDLL("psapi")
    kernel = ctypes.WinDLL("kernel32")
    h = kernel.GetCurrentProcess()
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    if not psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
        return 0.0
    return pmc.WorkingSetSize / (1024 * 1024)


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
    """Chinese source -> English, otherwise Chinese.  Crude but predictable."""
    cjk = len(_CJK.findall(text))
    letters = sum(1 for ch in text if ch.isalpha())
    return "en" if cjk >= max(2, letters * 0.25) else "zh"


def looks_meaningful(text: str) -> bool:
    s = text.strip()
    if len(s) < 2:
        return False
    if not any(ch.isalnum() or _CJK.match(ch) for ch in s):
        return False
    return True


# ---------------------------------------------------------------- UI Automation
@dataclass
class TextSnapshot:
    text: str
    source: str                      # uia | ocr | name
    app: str = ""
    control: str = ""
    hwnd: int = 0
    point: tuple[int, int] = (0, 0)
    rect: tuple[int, int, int, int] | None = None  # physical
    ms: float = 0.0
    detail: str = ""


class UIATextReader:
    """Hover text from UI Automation, with a cheap paragraph/line heuristic.

    Design notes measured on this machine (RTX 5060 / Win11 26200):
      * ControlFromPoint warm: 0.2-2 ms; cold: ~100-250 ms.
      * RangeFromPoint + ExpandToEnclosingUnit(Paragraph): 0.1-1 ms.
      * Chromium only exposes web text when started with
        ``--force-renderer-accessibility``; otherwise we fall through to OCR.
    """

    def __init__(self) -> None:
        import uiautomation as auto
        self.auto = auto
        auto.SetGlobalSearchTimeout(0.35)
        self._warmed = False
        self.last_detail = ""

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
        try:
            rng = pattern.RangeFromPoint(x, y)
        except Exception:
            return "", ""
        if rng is None:
            return "", ""
        for unit, label in ((auto.TextUnit.Paragraph, "paragraph"),
                            (auto.TextUnit.Line, "line")):
            try:
                r = pattern.RangeFromPoint(x, y)
                # uiautomation's wrapper sleeps OPERATION_WAIT_TIME (0.5 s) by
                # default on ExpandToEnclosingUnit.  Zero it or every Word
                # hover costs half a second even though the COM call is <1 ms.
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
        el = None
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
                self.last_detail = f"{ctype}.{cls} · TextPattern.{label}"
                try:
                    rect = tuple(int(v) for v in cur.BoundingRectangle)
                    rect = rect if len(rect) == 4 else None
                except Exception:
                    rect = None
                return TextSnapshot(
                    text=text, source="uia", app=app, control=ctype,
                    hwnd=fg, point=(x, y), rect=rect,
                    ms=(time.perf_counter() - t0) * 1000,
                    detail=self.last_detail,
                )
            try:
                cur = cur.GetParentControl()
            except Exception:
                cur = None

        # Leaf controls often carry the useful label in Name (buttons, links,
        # menu items, form labels) even without a TextPattern.
        generic = {"PaneControl", "CustomControl", "GroupControl", "WindowControl"}
        if ctype not in generic and looks_meaningful(name):
            self.last_detail = f"{ctype}.{cls} · Name"
            return TextSnapshot(
                text=name, source="name", app=app, control=ctype,
                hwnd=fg, point=(x, y), ms=(time.perf_counter() - t0) * 1000,
                detail=self.last_detail,
            )
        self.last_detail = f"{ctype}.{cls} · no text"
        return None


# ---------------------------------------------------------------- native OCR
@dataclass
class OcrLine:
    text: str
    rect: tuple[int, int, int, int]  # absolute physical x, y, w, h
    words: list[tuple[str, tuple[int, int, int, int]]] = field(default_factory=list)


class WindowsOcr:
    """Windows.Media.Ocr through the Python WinRT projection.

    Measured here: 5.9 ms for 800x220, 66-68 ms for 2560x1528, versus
    RapidOCR 122 ms / 624-658 ms for the same crops.  No model download.

    WinRT's ``.get()`` refuses to block on a single-threaded apartment, and a
    Qt GUI thread is STA.  The engine therefore lives on a dedicated MTA
    worker; callers hand in a BGRA array and wait for the (few-ms) result.
    """

    def __init__(self, language: str = "en-US") -> None:
        import queue
        self.language = language
        self._queue = queue.Queue()
        self._ready = threading.Event()
        self._error = ""
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="winocr")
        self._thread.start()
        if not self._ready.wait(4.0):
            raise RuntimeError("Windows OCR 初始化超时")
        if self._error:
            raise RuntimeError(self._error)

    def _create_engine(self):
        import winrt.windows.globalization as wglob
        import winrt.windows.media.ocr as wocr
        try:
            eng = wocr.OcrEngine.try_create_from_language(wglob.Language(self.language))
            if eng is not None:
                return eng, self.language
        except Exception:
            pass
        try:
            eng = wocr.OcrEngine.try_create_from_user_profile_languages()
            if eng is not None:
                return eng, "user-profile"
        except Exception:
            pass
        return None, ""

    def _loop(self) -> None:
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        except Exception:
            pass
        try:
            engine, used_lang = self._create_engine()
            if engine is None:
                raise RuntimeError("Windows OCR 无可用语言包")
            self._engine = engine
            self.language = used_lang
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            self._ready.set()
            return
        self._ready.set()
        while True:
            job = self._queue.get()
            if job is None:
                return
            arr, origin, event, box = job
            try:
                box["lines"] = self._recognize(arr, origin)
            except Exception as exc:
                box["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                event.set()

    def _recognize(self, arr, origin):
        import winrt.windows.graphics.imaging as imaging
        import winrt.windows.storage.streams as streams
        h, w = arr.shape[:2]
        writer = streams.DataWriter()
        writer.write_bytes(arr.tobytes())
        buf = writer.detach_buffer()
        sb = imaging.SoftwareBitmap.create_copy_from_buffer(
            buf, imaging.BitmapPixelFormat.BGRA8, int(w), int(h),
            imaging.BitmapAlphaMode.PREMULTIPLIED)
        result = self._engine.recognize_async(sb).get()
        ox, oy = origin
        out: list[OcrLine] = []
        for line in result.lines:
            pieces: list[str] = []
            boxes: list[tuple[int, int, int, int]] = []
            words: list[tuple[str, tuple[int, int, int, int]]] = []
            for word in line.words:
                box = word.bounding_rect
                rr = (int(box.x) + ox, int(box.y) + oy,
                      int(box.width), int(box.height))
                pieces.append(word.text)
                boxes.append(rr)
                words.append((word.text, rr))
            text = clean_text(" ".join(pieces), 3000)
            if not text:
                continue
            x0 = min(b[0] for b in boxes)
            y0 = min(b[1] for b in boxes)
            x1 = max(b[0] + b[2] for b in boxes)
            y1 = max(b[1] + b[3] for b in boxes)
            out.append(OcrLine(text=text, rect=(x0, y0, x1 - x0, y1 - y0),
                               words=words))
        return out

    def recognize_bgra(self, arr, origin: tuple[int, int] = (0, 0)) -> list[OcrLine]:
        if self._closed:
            raise RuntimeError("Windows OCR 已关闭")
        event = threading.Event()
        box: dict = {}
        self._queue.put((arr, origin, event, box))
        if not event.wait(6.0):
            raise RuntimeError("Windows OCR 超时")
        if "error" in box:
            raise RuntimeError(box["error"])
        return box.get("lines", [])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)


class ScreenCrop:
    """Small reusable BitBlt region grabber (physical pixels)."""

    def __init__(self, width: int, height: int) -> None:
        self.width = max(8, width)
        self.height = max(8, height)
        self._cap = win32.ScreenCapturer(self.width, self.height)

    def grab(self, x: int, y: int):
        return self._cap.grab(x, y)

    def close(self) -> None:
        self._cap.close()


def ocr_at(
    ocr: WindowsOcr,
    crop: ScreenCrop,
    x: int,
    y: int,
    band_w: int = 1000,
    band_h: int = 150,
) -> TextSnapshot | None:
    """OCR a horizontal band around the cursor and pick the line nearest it."""
    t0 = time.perf_counter()
    from PySide6.QtGui import QGuiApplication
    scr = QGuiApplication.primaryScreen()
    rect = scr.geometry() if scr else None
    scale = dpi_scale()
    scr_w = int((rect.width() if rect else 1920) * scale)
    scr_h = int((rect.height() if rect else 1080) * scale)
    bw = min(band_w, crop.width, scr_w)
    bh = min(band_h, crop.height, scr_h)
    bx = max(0, min(scr_w - bw, x - bw // 2))
    by = max(0, min(scr_h - bh, y - bh // 2))
    arr = crop.grab(bx, by)
    lines = ocr.recognize_bgra(arr, origin=(bx, by))
    if not lines:
        return None

    def distance(line: OcrLine) -> tuple[int, int]:
        lx, ly, lw, lh = line.rect
        dy = 0 if ly <= y <= ly + lh else min(abs(y - ly), abs(y - (ly + lh)))
        dx = 0 if lx <= x <= lx + lw else min(abs(x - lx), abs(x - (lx + lw)))
        return dy, dx

    line = min(lines, key=distance)
    dy, _ = distance(line)
    if dy > 26:
        return None
    text = clean_text(line.text, 1200)
    if not looks_meaningful(text):
        return None
    return TextSnapshot(
        text=text, source="ocr", app=window_title(foreground_hwnd()),
        control="OCR", hwnd=foreground_hwnd(), point=(x, y),
        rect=line.rect, ms=(time.perf_counter() - t0) * 1000,
        detail=f"Windows.Media.Ocr {ocr.language}",
    )


# ---------------------------------------------------------------- translation
class LocalMt:
    """Lazy Hy-MT3 (llama-server) with OPUS-MT int8 fallback."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._engine = None
        self.name = ""
        self.error = ""
        self.boot_ms = 0.0
        self.last_ms = 0.0

    def load(self) -> bool:
        with self._lock:
            if self._engine is not None:
                return True
            t0 = time.perf_counter()
            from app.models import by_id, load_local
            errors = []
            for mid in ("hymt3-1.8b-q4", "opus-mt-en-zh-int8"):
                try:
                    spec = by_id(mid)
                    if spec is None or not spec.installed:
                        errors.append(f"{mid}: 未安装")
                        continue
                    eng = load_local(spec)
                    try:
                        eng.translate(["Settings"], target="zh")
                    except Exception:
                        pass
                    self._engine = eng
                    self.name = ("Hy-MT3 1.8B · Q4 · CUDA"
                                 if mid.startswith("hymt") else "OPUS-MT int8 · CPU")
                    self.boot_ms = (time.perf_counter() - t0) * 1000
                    return True
                except Exception as exc:
                    errors.append(f"{mid}: {type(exc).__name__}: {exc}")
            self.error = "翻译引擎不可用: " + " | ".join(errors)
            return False

    def translate(self, text: str, lang: str | None = None) -> tuple[str, str, float]:
        if not self.load():
            raise RuntimeError(self.error)
        target = lang or target_lang(text)
        t0 = time.perf_counter()
        out = self._engine.translate([text], target=target)
        ms = (time.perf_counter() - t0) * 1000
        self.last_ms = ms
        return (out[0] if out else ""), self.name, ms

    def close(self) -> None:
        with self._lock:
            eng, self._engine = self._engine, None
            if eng is not None:
                try:
                    eng.close()
                except Exception:
                    pass


# ---------------------------------------------------------------- local Qwen
class QwenServer:
    """Local Qwen2.5-1.5B-Instruct behind the project's llama-server."""

    def __init__(self, port: int = 18082,
                 model: str | None = None,
                 exe: str | None = None) -> None:
        self.port = port
        self.model = Path(model or LAB / "models" /
                          "qwen2.5-1.5b-instruct-q4_k_m.gguf")
        self.exe = Path(exe or ROOT / "tools" / "llama" / "bin-cuda" /
                        "llama-server.exe")
        self._proc: subprocess.Popen | None = None
        self._log = None
        self._lock = threading.Lock()
        self.boot_ms = 0.0
        self.base = f"http://127.0.0.1:{port}"

    def _healthy(self) -> bool:
        try:
            with urllib.request.urlopen(self.base + "/health", timeout=0.4) as r:
                return r.status == 200
        except Exception:
            return False

    def ensure(self) -> None:
        with self._lock:
            if self._healthy():
                return
            if self._proc is not None and self._proc.poll() is None:
                # Give a just-started server a moment to bind.
                deadline = time.time() + 20
                while time.time() < deadline:
                    if self._healthy():
                        return
                    time.sleep(0.2)
                return
            if not self.model.exists():
                raise RuntimeError(f"缺少模型：{self.model}")
            if not self.exe.exists():
                raise RuntimeError(f"缺少 llama-server：{self.exe}")
            log_path = LAB / "evidence" / "qwen_server_lab.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log = open(log_path, "w", encoding="utf-8")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            t0 = time.perf_counter()
            self._proc = subprocess.Popen(
                [str(self.exe), "-m", str(self.model),
                 "--host", "127.0.0.1", "--port", str(self.port),
                 "-ngl", "99", "-c", "4096", "--no-webui"],
                cwd=str(ROOT), stdout=self._log, stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
            deadline = time.time() + 60
            while time.time() < deadline:
                if self._healthy():
                    self.boot_ms = (time.perf_counter() - t0) * 1000
                    return
                if self._proc.poll() is not None:
                    raise RuntimeError("Qwen server 启动失败，见 lab/evidence/qwen_server_lab.log")
                time.sleep(0.15)
            raise RuntimeError("Qwen server 启动超时")

    def chat(self, system: str, user: str, max_tokens: int = 320,
             temperature: float = 0.2) -> tuple[str, float]:
        self.ensure()
        body = {
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        t0 = time.perf_counter()
        req = urllib.request.Request(
            self.base + "/v1/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.load(resp)
        um = resp.headers.get("X-Llama-Server-Timings") if resp else None
        _ = um
        text = (data.get("choices") or [{}])[0].get("message", {}).get(
            "content", "").strip()
        return text, (time.perf_counter() - t0) * 1000

    def close(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if self._log is not None:
                try:
                    self._log.close()
                except Exception:
                    pass
                self._log = None
