"""GGUF 大模型通过常驻 llama-server 提供翻译。

为什么不进程内推理：GGUF 依赖 llama.cpp 的 C++ 运行时，Python 侧只能走
HTTP 或 ctypes。llama-server 自带 OpenAI 兼容接口，一条请求就能批量翻完
一屏区域；它崩了也只是这一次降级，不会拖垮界面线程。

批量协议（提速关键，见 translate）：
  - 流式（stream=True）按位置对齐：每译完一行就回调 on_line，上层译完
    一行贴一行，首行延迟从"整批耗时"降到"单行耗时"。
  - 行数不齐时不再整屏逐条串行重译：并发发单条请求（server 默认 4 个
    slot，continuous batching 并行解码），尾延迟降数倍。
  - 刻意不用编号输出协议：实测编号让模型每行多吐 2–4 个 token，11 条
    短标签批从 259ms 涨到 486ms，近乎翻倍，得不偿失。

后端按优先级自动挑：
  cuda  —— 有 NVIDIA 卡时全层 offload，1.8B 批量 11 行约 0.16s（CPU 要 1.1s）
  cpu   —— 兜底，约 1.1s
Vulkan 实测在 batch=1 的小请求上比 CPU 还慢，所以不做候选。

代价是模型要常驻（GPU 走显存，约 1.8GB），切换或退出时必须 close()，
否则会留下孤儿进程。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .registry import ModelSpec

LANG_NAME = {
    "zh": "Simplified Chinese",
    "zh-hant": "Traditional Chinese",
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
}

# CUDA 后端除 ggml-cuda.dll 外还要这三个运行库，缺一个就退回 CPU
CUDA_RUNTIME = ("ggml-cuda.dll", "cudart64_13.dll",
                "cublas64_13.dll", "cublasLt64_13.dll")

_GREETING = re.compile(r"^\s*(\d+\s*[.、)]|[（(]\d+[）)]|[-*•])\s*")
_WRAPPED = re.compile(r'^["“”「『\']+|["“”」』\']+$')


def llama_root() -> Path:
    """llama.cpp 二进制根目录，下面的 bin/ 与 bin-cuda/ 是两套后端。"""
    env = os.environ.get("TRANSE_LLAMA_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "tools" / "llama"


def backends() -> list[tuple[str, Path, int]]:
    """按优先级返回可用后端：(名字, 目录, offload 层数)。"""
    root = llama_root()
    out: list[tuple[str, Path, int]] = []
    cuda = root / "bin-cuda"
    if (cuda / "llama-server.exe").is_file() and all(
            (cuda / d).is_file() for d in CUDA_RUNTIME):
        out.append(("cuda", cuda, 99))
    cpu = root / "bin"
    if (cpu / "llama-server.exe").is_file():
        out.append(("cpu", cpu, 0))
    return out


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _clean(line: str) -> str:
    out = _WRAPPED.sub("", (line or "").strip())
    out = _GREETING.sub("", out)
    return out.strip()


class LlamaServerTranslator:
    """把 llama-server 包成和 MarianOnnxTranslator 同样的 translate() 接口。"""

    def __init__(self, spec: ModelSpec, threads: int = 8, ctx: int = 2048,
                 boot_timeout: float = 120.0):
        if not spec.installed:
            raise FileNotFoundError(f"模型未安装：{spec.id}")
        cands = backends()
        if not cands:
            raise FileNotFoundError(
                f"缺少 llama-server.exe（找过 {llama_root()} 下的 bin-cuda、bin）")

        self.spec = spec
        self.name = f"local:{spec.id}"
        self.backend = "cpu"
        self.threads = threads
        self.ctx = ctx
        self.boot_ms = 0.0
        self.last_ms = 0.0
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._log = None
        self._base = ""
        self.port = 0

        errors: list[str] = []
        for name, exe_dir, ngl in cands:
            try:
                t0 = time.perf_counter()
                self._boot(spec, exe_dir, ngl, boot_timeout)
                self.boot_ms = (time.perf_counter() - t0) * 1000
                self.backend = name
                return
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                self.close()
        raise RuntimeError("llama-server 各后端都起不来：\n" + "\n".join(errors))

    # ------------------------------------------------------------------
    def _boot(self, spec: ModelSpec, exe_dir: Path, ngl: int,
              boot_timeout: float) -> None:
        exe = exe_dir / "llama-server.exe"
        weights = spec.dir / spec.files[0].local
        self.backend = exe_dir.name.replace("bin-", "") or "cpu"
        self.port = _free_port()
        self._base = f"http://127.0.0.1:{self.port}"
        self._log = open(spec.dir / f"server-{self.backend}.log", "w",
                         encoding="utf-8", errors="replace")
        argv = [
            str(exe), "-m", str(weights),
            "--host", "127.0.0.1", "--port", str(self.port),
            "-t", str(self.threads), "-c", str(self.ctx),
            "--jinja", "--no-warmup",
        ]
        if ngl:
            argv += ["-ngl", str(ngl)]
        self._proc = subprocess.Popen(
            argv, stdout=self._log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            cwd=str(spec.dir),
        )
        self._await_ready(boot_timeout)
        self.warmup()

    def _await_ready(self, timeout: float) -> None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(
                    f"进程退出（code {self._proc.returncode}）{self._log_tail()}")
            try:
                with urllib.request.urlopen(f"{self._base}/health", timeout=2) as r:
                    if r.status == 200:
                        return
            except urllib.error.HTTPError:
                pass          # 503 = 还在加载权重
            except Exception:
                pass
            time.sleep(0.25)
        raise TimeoutError(f"{timeout:.0f}s 内未就绪")

    def _log_tail(self, n: int = 6) -> str:
        try:
            lines = (self.spec.dir / f"server-{self.backend}.log").read_text(
                "utf-8", "replace").splitlines()
            return "\n" + "\n".join(lines[-n:])
        except Exception:
            return ""

    # ------------------------------------------------------------------
    _UI_HINT = (
        "If a line is a short UI label, use the conventional wording found in "
        "localized software (for example Back is 返回, Apply is 应用, "
        "Master Volume is 主音量), not a literal word-for-word rendering."
    )

    def _post(self, texts: list[str], target: str, fire=None) -> str:
        """发一次翻译请求。传 fire 时走 SSE 流式：每凑齐一个完整行就按
        输出顺序回调 fire(行下标, 译文)（位置对齐，批末再校验行数）。"""
        lang = LANG_NAME.get(target, "Simplified Chinese")
        n = len(texts)
        system = (
            f"You are a translation engine. Translate every line of the user text into {lang}. "
            "Output exactly one line per input line, in the same order, with no numbering, "
            "no prefixes, no quotes and no explanation. " + self._UI_HINT
        )
        body = {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": "\n".join(texts)},
            ],
            "temperature": 0.0,
            "max_tokens": min(1024, max(64, sum(len(t) for t in texts) * 3)),
        }
        stream = fire is not None and n > 1
        if stream:
            body["stream"] = True
        req = urllib.request.Request(
            f"{self._base}/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            if not stream:
                data = json.loads(resp.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"].strip()
            parts: list[str] = []
            buf = ""
            idx = 0
            for raw in resp:                      # SSE: data: {...}\n\n
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    delta = json.loads(payload)["choices"][0]["delta"].get("content") or ""
                except Exception:
                    continue
                if not delta:
                    continue
                parts.append(delta)
                buf += delta
                while "\n" in buf:
                    done_line, buf = buf.split("\n", 1)
                    val = _clean(done_line)
                    if val and idx < n:
                        fire(idx, val)
                        idx += 1
            if buf.strip():                       # 末行可能不带换行
                val = _clean(buf)
                if val and idx < n:
                    fire(idx, val)
            return "".join(parts).strip()

    def _batch(self, texts: list[str], target: str,
               fire=None) -> list[str | None]:
        """逐行结果；None = 行数不齐，交给 translate 并发重译。"""
        if len(texts) == 1:
            return [_clean(self._post(texts, target))]
        raw = self._post(texts, target, fire=fire)
        lines = [_clean(l) for l in raw.splitlines() if l.strip()]
        if len(lines) != len(texts):
            # 模型多吐或少吐一行：位置对齐不可信，全部标记重译。
            # 流式可能已贴出几行错位译文，重译结果会经回调覆盖修正。
            return [None] * len(texts)
        return lines

    # ------------------------------------------------------------------
    def translate(self, texts: list[str], target: str = "zh",
                  source: str = "en", on_line=None) -> list[str]:
        """on_line(i, 译文)：第 i 行就绪即回调（流式或补译）。回调可能来自
        工作线程，内部已串行化；回调异常被吞掉，不影响翻译主流程。"""
        if not texts:
            return []
        t0 = time.perf_counter()
        cb_lock = threading.Lock()

        def fire(i: int, val: str) -> None:
            if on_line is None or not val:
                return
            with cb_lock:
                try:
                    on_line(i, val)
                except Exception:
                    pass

        with self._lock:
            out = self._batch(texts, target, fire=fire)
            missing = [i for i, v in enumerate(out) if not v]
            if len(missing) == 1:
                i = missing[0]
                out[i] = _clean(self._post([texts[i]], target))
                fire(i, out[i])
            elif missing:
                # server 默认 n_slots=4：并发发单条请求，continuous batching
                # 并行解码，比旧的"整屏逐条串行重译"快数倍
                with ThreadPoolExecutor(max_workers=min(4, len(missing))) as ex:
                    futs = {ex.submit(self._post, [texts[i]], target): i
                            for i in missing}
                    for fut in as_completed(futs):
                        i = futs[fut]
                        out[i] = _clean(fut.result())
                        fire(i, out[i])
        self.last_ms = (time.perf_counter() - t0) * 1000
        return [v or "" for v in out]

    def warmup(self) -> None:
        try:
            self.translate(["Settings"], "zh")
        except Exception:
            pass

    # ------------------------------------------------------------------
    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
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

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def load_local(spec: ModelSpec) -> LlamaServerTranslator:
    return LlamaServerTranslator(spec)
