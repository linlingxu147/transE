"""离线发音：SAPI 常驻工作线程。

为什么单独一条线程：
  * COM 每线程要 CoInitialize，且在哪个线程建的对象只能在哪个线程用；
  * 每次新建 SpVoice 冷启动约 1s，用户按下喇叭要等这么久就不能接受。
所以启动时预热一次，之后只往队列塞文本，`Speak(..., 0)` 同步播放在工作线程里排队。
"""
from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path

RETRY_BACKOFF = 2.0      # SAPI 瞬时失败后的重试冷却（秒）

VENDOR = Path(__file__).resolve().parent / "vendor"


class Speaker:
    def __init__(self, rate: int = 0):
        self.rate = rate
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._voice = None
        self._lock = threading.Lock()
        self._failed = False
        self._fail_ts = 0.0

    # ---- 生命周期 ----
    def _note_failure(self) -> None:
        """记录一次失败但不永久禁用：冷却后 say() 会重建/重试。"""
        self._failed = True
        self._fail_ts = time.monotonic()

    def warm(self) -> None:
        """提前把 COM 和 Voice 建好，别让第一声等 1 秒。"""
        self._ensure()

    def _ensure(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, daemon=True, name="sapi")
            self._thread.start()

    def _run(self) -> None:
        try:
            if str(VENDOR) not in sys.path:
                sys.path.insert(0, str(VENDOR))
            import comtypes
            import comtypes.client
            comtypes.CoInitialize()
            self._voice = comtypes.client.CreateObject("SAPI.SpVoice")
            try:
                self._voice.Rate = int(self.rate)
            except Exception:
                pass
        except Exception:
            self._voice = None
            self._note_failure()
            return
        while True:
            text = self._q.get()
            try:
                if text is None:
                    return
                if self._voice is not None:
                    self._voice.Speak(text, 0)      # 同步：本线程内顺序播
            except Exception:
                # COM/SAPI 偶发失败（音频设备切换、引擎忙）：只冷却重试，
                # 一次异常就永久静音会让用户只能重启整个程序。
                self._note_failure()
            finally:
                self._q.task_done()

    # ---- 对外 ----
    def say(self, text: str) -> None:
        t = (text or "").strip()
        if not t:
            return
        if self._failed:
            if time.monotonic() - self._fail_ts < RETRY_BACKOFF:
                return
            self._failed = False        # 冷却结束：允许 _ensure 重建线程/重试
            self._voice = None
        self._ensure()
        # 只留最新一条：连点喇叭时不要排队念一串旧词
        while not self._q.empty():
            try:
                self._q.get_nowait()
                self._q.task_done()
            except Exception:
                break
        self._q.put(t)

    def available(self) -> bool:
        return not self._failed

    def shutdown(self) -> None:
        try:
            if self._thread is not None and self._thread.is_alive():
                self._q.put(None)
                self._thread.join(timeout=1.5)
        except Exception:
            pass
        self._thread = None
        self._voice = None


_default: Speaker | None = None
_guard = threading.Lock()


def speaker() -> Speaker:
    """全局单例：整个应用一条 SAPI 线程足够。"""
    global _default
    with _guard:
        if _default is None:
            _default = Speaker()
        return _default
