"""语境监督环（第二轮重设计 ④）：慢环监督者，异步修跨域错译、保术语一致。

快环（Hy-MT3 逐行翻译）不变；监督者在窗口/页面切换时异步跑一次本地 Qwen1.5B，
读整屏文字产出 {主题, 语域, 术语表}，注入 TranslateService.screen_context。
实测（lab/v2 E3）：整短语跨域错译 4/5 修对，术语一致性 5/5，快环延迟基本不变。

边界：1.5B 术语表偏短语级，可用质量需 7B+；监督者每屏一次，不挡逐行翻译。
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from .models.llama_server import backends, _free_port
from .models.registry import by_id
from .uia_text import clean_text, window_title

_SYSTEM = ("你是屏幕语境分析器。读整屏文字，只输出一个 JSON 对象："
           '{"topic":"一句话主题","register":"ui|document|subtitle",'
           '"glossary":{"英文术语":"固定中文译法"}}。'
           "glossary 收录屏内会被反复翻译、且有歧义的词，译法要符合该应用语境。不要输出别的。")


def _qwen_dir() -> Path:
    spec = by_id("qwen2.5-1.5b-q4")
    if spec is not None and spec.installed:
        return spec.dir
    lab = Path(__file__).resolve().parents[1] / "lab" / "models"
    if (lab / "qwen2.5-1.5b-instruct-q4_k_m.gguf").is_file():
        return lab
    return spec.dir if spec is not None else Path()


def qwen_available() -> bool:
    return (_qwen_dir() / "qwen2.5-1.5b-instruct-q4_k_m.gguf").is_file()


class QwenChat:
    """自管一个文本聊天 llama-server（与翻译/VLM 引擎独立）。"""

    def __init__(self, boot_timeout: float = 120.0):
        self._proc = None
        self._log = None
        self._base = ""
        self.port = 0
        self.boot_ms = 0.0
        self._lock = threading.RLock()
        self._boot_timeout = boot_timeout
        self._closed = False        # close() 之后不再起进程，否则 shutdown 后的
                                    # 后台 _work 会把 server 重新拉起来变孤儿

    @property
    def alive(self):
        return self._proc is not None and self._proc.poll() is None

    def ensure(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("Qwen server 已关闭")
            if self.alive:
                return
            try:
                self._boot()
            except Exception:
                # 启动失败/超时：不清理会留下仍在加载的进程和打开的日志句柄
                self._shutdown()
                raise

    def _shutdown(self):
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        log, self._log = self._log, None
        if log is not None:
            try:
                log.close()
            except Exception:
                pass

    def _boot(self):
            d = _qwen_dir()
            model = d / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
            if not model.is_file():
                raise FileNotFoundError("Qwen 语境模型未就位")
            cands = backends()
            if not cands:
                raise FileNotFoundError("缺少 llama-server.exe")
            name, exe_dir, ngl = cands[0]
            self.port = _free_port()
            self._base = f"http://127.0.0.1:{self.port}"
            self._log = open(d / f"qwen-server-{name}.log", "w", encoding="utf-8", errors="replace")
            argv = [str(exe_dir / "llama-server.exe"), "-m", str(model),
                    "--host", "127.0.0.1", "--port", str(self.port),
                    "-c", "4096", "--jinja", "--no-warmup", "--no-webui"]
            if ngl:
                argv += ["-ngl", str(ngl)]
            t0 = time.perf_counter()
            self._proc = subprocess.Popen(
                argv, stdout=self._log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=str(d))
            try:
                from .models.llama_server import adopt
                adopt(self._proc)
            except Exception:
                pass
            deadline = time.perf_counter() + self._boot_timeout
            while time.perf_counter() < deadline:
                if self._proc.poll() is not None:
                    raise RuntimeError("Qwen server 启动失败")
                try:
                    with urllib.request.urlopen(self._base + "/health", timeout=1) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.2)
            else:
                raise RuntimeError("Qwen server 启动超时")
            self.boot_ms = (time.perf_counter() - t0) * 1000

    def chat(self, system: str, user: str, max_tokens: int = 300,
             temperature: float = 0.1) -> str:
        self.ensure()
        body = {"messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "temperature": temperature, "max_tokens": max_tokens}
        req = urllib.request.Request(self._base + "/v1/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.load(r)
        return data["choices"][0]["message"]["content"].strip()

    def close(self):
        with self._lock:
            self._closed = True
            self._shutdown()


def pull_window_text(hwnd: int, limit: int = 1500) -> str:
    """UIA 整窗取文（Name + TextPattern），BFS 限 200 控件。在调用线程初始化 COM。"""
    if not hwnd:
        return ""
    try:
        import sys
        vendor = str(Path(__file__).resolve().parent / "vendor")
        if vendor not in sys.path:
            sys.path.insert(0, vendor)
        import uiautomation as auto
        auto.SetGlobalSearchTimeout(0.3)
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return ""
        out: list[str] = []
        queue = [root]
        seen = 0
        while queue and seen < 200 and sum(len(s) for s in out) < limit:
            el = queue.pop(0)
            seen += 1
            try:
                name = clean_text(el.Name or "", 200)
                if name:
                    out.append(name)
            except Exception:
                pass
            try:
                tp = el.GetTextPattern()
                if tp is not None:
                    t = clean_text(tp.DocumentRange.GetText(800), 800)
                    if t:
                        out.append(t)
            except Exception:
                pass
            try:
                queue.extend(el.GetChildren())
            except Exception:
                pass
        # 去重保序
        uniq = list(dict.fromkeys(out))
        return "\n".join(uniq)[:limit]
    except Exception:
        return ""


class ScreenSupervisor(QObject):
    """异步监督者。trigger(hwnd) 去抖后在后台跑一次，注入 service.screen_context。"""

    context_ready = Signal(dict)
    status = Signal(str)

    def __init__(self, service):
        super().__init__()
        self.service = service
        self.qwen = QwenChat()
        self._enabled = False
        self._busy = False
        self._pending = 0
        self._lock = threading.Lock()
        self.context_ready.connect(self._apply)

    def set_enabled(self, on: bool):
        self._enabled = on
        if not on:
            self.service.set_screen_context()
            self.status.emit("语境监督已关闭")
        else:
            self.status.emit("语境监督已开启：切换窗口时异步分析屏幕")

    def trigger(self, hwnd: int):
        if not self._enabled or not hwnd:
            return
        with self._lock:
            self._pending = hwnd
            if self._busy:
                return
            self._busy = True
        threading.Thread(target=self._work, daemon=True, name="supervisor").start()

    def _work(self):
        hwnd = 0
        try:
            time.sleep(0.5)                      # 去抖：等窗口稳定
            with self._lock:
                hwnd = self._pending
            app = window_title(hwnd)
            text = pull_window_text(hwnd)
            if len(text) < 12:
                return
            raw = self.qwen.chat(_SYSTEM, f"应用：{app}\n屏幕文字：\n{text}")
            m = re.search(r"\{.*\}", raw, re.S)
            ctx = {"topic": "", "register": "ui", "glossary": {}}
            if m:
                try:
                    obj = json.loads(m.group(0))
                    ctx = {"topic": obj.get("topic", ""),
                           "register": obj.get("register", "ui"),
                           "glossary": obj.get("glossary", {}) or {}}
                except Exception:
                    pass
            self.context_ready.emit(ctx)
        except Exception as exc:
            self.status.emit(f"语境监督失败：{exc}")
        finally:
            with self._lock:
                self._busy = False
                again = self._pending != hwnd
            if again:
                self.trigger(self._pending)

    def _apply(self, ctx: dict):
        self.service.set_screen_context(ctx.get("topic", ""), ctx.get("register", "ui"),
                                        ctx.get("glossary", {}))
        g = ctx.get("glossary", {})
        self.status.emit(f"语境：{ctx.get('topic', '')[:24]} · 术语 {len(g)} 条")

    def shutdown(self):
        self.qwen.close()