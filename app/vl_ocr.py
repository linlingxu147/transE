"""VLM 精读车道（第二轮重设计 ③）：PaddleOCR-VL-1.5 补传统 OCR 的洞。

0.9B OCR 专用视觉模型（GGUF / llama.cpp / CUDA），实测：
  * 表格 819ms 全召回且输出结构化网格（Windows OCR 66ms 丢小号粗体表头）；
  * 风格化游戏文字 68ms 全召回（RapidOCR 1664ms 漏行）。
定位：密车道升级 + 难例精读。不返回逐行 bbox，故用于"整块读懂"而非逐行贴膜。

自管一个带 --mmproj 的 llama-server（与翻译引擎相互独立），懒加载、可关闭。
"""
from __future__ import annotations

import base64
import io
import json
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np

from .models.llama_server import _free_port, adopt, backends
from .models.registry import by_id, models_root

PROMPTS = {"ocr": "OCR:", "table": "Table:"}
DEFAULT_MODEL_ID = "paddleocr-vl-1.5"


def _files_for(model_id: str):
    """从注册表推断权重与投影头文件名，不再写死 PaddleOCR 的命名。"""
    spec = by_id(model_id)
    if spec is None:
        return None, None, None
    ggufs = [f.local for f in spec.files if f.local.endswith(".gguf")]
    model = next((x for x in ggufs if "mmproj" not in x.lower()), None)
    mmproj = next((x for x in ggufs if "mmproj" in x.lower()), None)
    return spec, model, mmproj


def _model_dir(model_id: str = DEFAULT_MODEL_ID) -> Path:
    """优先注册表安装目录；其次 lab/v2/models 实验副本（测试版免重复下载）。"""
    spec, model, _mmproj = _files_for(model_id)
    if spec is not None and spec.installed:
        return spec.dir
    lab = Path(__file__).resolve().parents[1] / "lab" / "v2" / "models"
    if model and (lab / model).is_file():
        return lab
    if spec is not None:
        return spec.dir
    return models_root() / "ocr" / model_id


def available(model_id: str = DEFAULT_MODEL_ID) -> bool:
    spec, model, mmproj = _files_for(model_id)
    if not (spec and model and mmproj):
        return False
    d = _model_dir(model_id)
    return (d / model).is_file() and (d / mmproj).is_file()


class VlOcrEngine:
    def __init__(self, boot_timeout: float = 120.0,
                 model_id: str = DEFAULT_MODEL_ID):
        self.model_id = model_id
        self._proc: subprocess.Popen | None = None
        self._log = None
        self._base = ""
        self.port = 0
        self.boot_ms = 0.0
        self.last_ms = 0.0
        self._lock = threading.RLock()
        self._boot_timeout = boot_timeout
        self.backend = ""
        self._closed = False

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def ensure(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("VLM server 已关闭")
            if self.alive:
                return
            try:
                self._boot()
            except Exception:
                # 启动失败或健康检查超时：进程可能还活着（正在加载权重），
                # 不掐掉就是一份 1.9GB 的孤儿 llama-server + 泄漏的日志句柄。
                self._shutdown()
                raise

    def _shutdown(self) -> None:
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

    def _boot(self) -> None:
        d = _model_dir(self.model_id)
        _spec, model_name, mmproj_name = _files_for(self.model_id)
        if not model_name or not mmproj_name:
            raise FileNotFoundError(f"{self.model_id} 未在注册表登记 GGUF")
        model, mmproj = d / model_name, d / mmproj_name
        tmpl = d / "chat_template.jinja"
        if not model.is_file() or not mmproj.is_file():
            raise FileNotFoundError(f"{self.model_id} 模型未就位")
        cands = backends()
        if not cands:
            raise FileNotFoundError("缺少 llama-server.exe")
        name, exe_dir, ngl = cands[0]
        self.backend = name
        self.port = _free_port()
        self._base = f"http://127.0.0.1:{self.port}"
        self._log = open(d / f"vl-server-{name}.log", "w", encoding="utf-8", errors="replace")
        argv = [str(exe_dir / "llama-server.exe"), "-m", str(model),
                "--mmproj", str(mmproj),
                "--host", "127.0.0.1", "--port", str(self.port),
                "-c", "4096", "--no-webui"]
        if tmpl.is_file():
            argv += ["--chat-template-file", str(tmpl)]
        if ngl:
            argv += ["-ngl", str(ngl)]
        t0 = time.perf_counter()
        self._proc = subprocess.Popen(
            argv, stdout=self._log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=str(d))
        adopt(self._proc)       # 挂进 kill-on-close 作业：本进程崩了也不留孤儿
        deadline = time.perf_counter() + self._boot_timeout
        while time.perf_counter() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError("VLM server 启动失败，见 vl-server 日志")
            try:
                with urllib.request.urlopen(self._base + "/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("VLM server 启动超时")
        self.boot_ms = (time.perf_counter() - t0) * 1000

    @staticmethod
    def _png_b64(arr: np.ndarray) -> str:
        from PIL import Image
        rgb = arr[:, :, :3][:, :, ::-1]
        buf = io.BytesIO()
        Image.fromarray(np.ascontiguousarray(rgb)).save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()

    def recognize_bgra(self, arr: np.ndarray, mode: str = "ocr") -> str:
        self.ensure()
        b64 = self._png_b64(arr)
        body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPTS.get(mode, mode)},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}],
            "temperature": 0.0, "max_tokens": 3000}
        t0 = time.perf_counter()
        req = urllib.request.Request(self._base + "/v1/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.load(r)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return data["choices"][0]["message"]["content"].strip()

    def recognize_path(self, path, mode: str = "ocr") -> str:
        b64 = base64.b64encode(Path(path).read_bytes()).decode()
        self.ensure()
        body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPTS.get(mode, mode)},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}],
            "temperature": 0.0, "max_tokens": 3000}
        t0 = time.perf_counter()
        req = urllib.request.Request(self._base + "/v1/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.load(r)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return data["choices"][0]["message"]["content"].strip()

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=5)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
            if self._log:
                try:
                    self._log.close()
                except Exception:
                    pass
                self._log = None