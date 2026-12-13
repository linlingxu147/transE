"""Windows.Media.Ocr 快车道（WinRT 投影，随仓库 vendor）。

实测（本机 i7-14650HX / Win11）：1480×515 表格 21.5 ms，悬停窄带 6–40 ms。
代价是召回有洞：22 px 的小号粗体表头会整块丢失（Q2/Q3/Q4），所以：
  * Lens 翻译模式默认走这里；
  * 表格 / 精读必须换 RapidOCR 密车道（见 app/lens.py 的通道选择）。

WinRT 的 ``.get()`` 不能在 STA（Qt 主线程）上阻塞，因此引擎放在专用 MTA
线程，调用方只投递 BGRA 数组并等待几毫秒的结果。
"""
from __future__ import annotations

import ctypes
import queue
import threading
from dataclasses import dataclass, field

from .uia_text import clean_text

INIT_TIMEOUT = 4.0

_anchor_lock = threading.Lock()
_anchor_started = False


def _ensure_mta_anchor() -> None:
    """WinRT 投影的进程级陷阱（实测复现）：第一个进入 MTA 的线程一旦退出，
    进程 MTA 随之销毁，之后任何线程再做 WinRT 激活直接段错误。
    用一条常驻锚线程把 MTA 保活到进程结束，工作线程才能自由初始化/退出。
    锚线程只 CoInitializeEx 后永久 park，不持有任何 WinRT 对象，CPU 为 0。
    """
    global _anchor_started
    with _anchor_lock:
        if _anchor_started:
            return

        def _park():
            try:
                ctypes.windll.ole32.CoInitializeEx(None, 0)
            except Exception:
                pass
            threading.Event().wait()

        threading.Thread(target=_park, daemon=True,
                         name="winocr-mta").start()
        _anchor_started = True


@dataclass
class OcrLine:
    text: str
    rect: tuple[int, int, int, int]  # x, y, w, h（与入参 origin 同一坐标系）
    words: list[tuple[str, tuple[int, int, int, int]]] = field(default_factory=list)


class WindowsOcr:
    def __init__(self, language: str = "en-US") -> None:
        self.language = language
        self._queue: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._error = ""
        self._closed = False
        _ensure_mta_anchor()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="winocr")
        self._thread.start()
        if not self._ready.wait(INIT_TIMEOUT):
            # 初始化还在跑：标记放弃并投 sentinel，让线程完成后自行退出，
            # 否则它会永远停在 queue.get 上，每次失败构造泄漏一条线程。
            self._closed = True
            self._queue.put(None)
            raise RuntimeError("Windows OCR 初始化超时")
        if self._error:
            raise RuntimeError(self._error)

    def _create_engine(self):
        import winrt.windows.globalization as wglob
        import winrt.windows.media.ocr as wocr
        try:
            eng = wocr.OcrEngine.try_create_from_language(
                wglob.Language(self.language))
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
        engine = None
        try:
            try:
                engine, used_lang = self._create_engine()
                if engine is None:
                    raise RuntimeError("Windows OCR 无可用语言包")
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"
                self._ready.set()
                return
            if self._closed:
                # 构造方已超时放弃：别进入队列循环，直接走清理退出
                return
            self._engine = engine
            self.language = used_lang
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
        finally:
            # WinRT 引擎必须在创建它的线程上释放，并在退出前 CoUninitialize：
            # 否则解释器收尾时主线程析构引擎，打进已随线程死掉的 MTA，
            # 进程退出直接段错误（实测 close() 后 exit code 139）。
            self._engine = None
            engine = None
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass

    def _recognize(self, arr, origin) -> list[OcrLine]:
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
                b = word.bounding_rect
                rr = (int(b.x) + ox, int(b.y) + oy,
                      int(b.width), int(b.height))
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
