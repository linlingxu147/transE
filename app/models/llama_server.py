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

import ctypes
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

# ---------------------------------------------------------------- 采样参数
# 混元模型卡（tencent/Hy-MT3-7B）给的推荐值是 temperature 0.7 / top_p 0.6 /
# top_k 20 / repetition_penalty 1.05，并明确"模型没有默认 system_prompt"。
# 那组参数是给"人读的整段翻译"调的；这里是逐行对齐上屏，0.7 会偶发多吐
# 一行或调换行序，_batch 的行数校验就会整批重译——反而更慢、更不稳。
# 所以温度默认压到 0.2，其余按官方；四个值都能用环境变量覆盖，供 A/B
# （tools/ab_mt.py 直接把同一批文本跑成对照表，不用改代码）。
_SAMPLING_ENV = {
    "temperature": ("TRANSE_MT_TEMP", 0.2, float),
    "top_p": ("TRANSE_MT_TOP_P", 0.6, float),
    "top_k": ("TRANSE_MT_TOP_K", 20, int),
    "repetition_penalty": ("TRANSE_MT_REP", 1.05, float),
}

# system 变体：full 是原来的写法；minimal 只留"逐行对齐"这条硬约束；
# off 完全不注入 system（最接近模型卡描述的用法，但行对齐要靠模型自觉）。
SYSTEM_VARIANTS = ("full", "minimal", "off")


def _env_num(name: str, fallback, cast):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return fallback
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return fallback


def default_sampling() -> dict:
    """官方推荐参数 × 环境变量覆盖。每次构造引擎时读一次。

    不在请求路径上读，是因为实时链路一秒能发好几批：读环境变量虽然便宜，
    但会让"同一次会话里参数悄悄变了"这种问题变得无法复现。
    """
    return {k: _env_num(env, fb, cast)
            for k, (env, fb, cast) in _SAMPLING_ENV.items()}


def default_system() -> str:
    v = (os.environ.get("TRANSE_MT_SYSTEM") or "full").strip().lower()
    return v if v in SYSTEM_VARIANTS else "full"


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


# ---------------------------------------------------------------- 子进程收尸
# llama-server 常驻 2.2 GB，本程序崩一次它就变孤儿。一个晚上崩几次，
# 提交内存就被十几份孤儿吃穿，之后连 onnxruntime 都起不来
# （现象：窗口一闪，控制台全是 OpenBLAS / bad allocation）。
# 两道保险：
#   1) 子进程挂进 kill-on-close 的 Job Object——本进程无论怎么死，它跟着死；
#   2) 启动时按「父进程已不在」扫一遍残留，清掉历史孤儿。
_JOB = None


def _job_handle():
    """建一个 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE 的作业对象，进程级单例。"""
    global _JOB
    if _JOB is not None:
        return _JOB

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class _EXT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BASIC),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    try:
        k = ctypes.windll.kernel32
        # 句柄是 64 位；不声明 restype/argtypes 会被按 c_int 截断，
        # AssignProcessToJobObject 静默失败，孤儿照样留下。
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.SetInformationJobObject.restype = ctypes.c_int
        k.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k.AssignProcessToJobObject.restype = ctypes.c_int
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        job = k.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _EXT()
        info.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(job, 9, ctypes.byref(info),
                                         ctypes.sizeof(info)):   # 9 = Extended
            k.CloseHandle(job)
            return None
        _JOB = job
        return job
    except Exception:
        return None


def _adopt(proc: subprocess.Popen) -> None:
    """把刚起的子进程放进作业对象；失败就算了，不影响启动。"""
    job = _job_handle()
    if job is None:
        return
    try:
        ctypes.windll.kernel32.AssignProcessToJobObject(
            ctypes.c_void_p(job), ctypes.c_void_p(int(proc._handle)))
    except Exception:
        pass


def _kill(proc) -> None:
    """终止子进程：先 terminate，等不到就 kill。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _snapshot() -> dict[int, int]:
    """pid -> ppid。Toolhelp 快照，不依赖 psutil。"""
    class _PE32(ctypes.Structure):
        _fields_ = [("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
                    ("th32ProcessID", ctypes.c_uint32),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", ctypes.c_uint32),
                    ("cntThreads", ctypes.c_uint32),
                    ("th32ParentProcessID", ctypes.c_uint32),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", ctypes.c_uint32),
                    ("szExeFile", ctypes.c_wchar * 260)]

    out: dict[int, int] = {}
    try:
        k = ctypes.windll.kernel32
        # 句柄是 64 位：不声明 restype/argtypes 会被按 c_int 截断
        k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        k.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        snap = k.CreateToolhelp32Snapshot(2, 0)      # TH32CS_SNAPPROCESS
        if not snap or snap == (1 << 64) - 1:
            return out
        e = _PE32()
        e.dwSize = ctypes.sizeof(_PE32)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = int(e.th32ParentProcessID)
            ok = k.Process32NextW(snap, ctypes.byref(e))
        k.CloseHandle(snap)
    except Exception:
        pass
    return out


def _exe_of(pid: int) -> str:
    try:
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        h = k.OpenProcess(0x1000, False, pid)        # QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_uint32(1024)
        ok = k.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf,
                                          ctypes.byref(size))
        k.CloseHandle(ctypes.c_void_p(h))
        return buf.value if ok else ""
    except Exception:
        return ""


adopt = _adopt       # 给别的模块（语境监督环）复用，别各写一份


def reap_orphans(quiet: bool = False) -> int:
    """杀掉「可执行文件在本工具 tools/llama 下、但父进程已经没了」的残留。"""
    try:
        root_s = str(llama_root().resolve()).lower()
    except Exception:
        return 0
    snap = _snapshot()
    me = os.getpid()
    killed = 0
    for pid, ppid in snap.items():
        if pid == me or pid in (0, 4):
            continue
        exe = _exe_of(pid)
        if not exe or not exe.lower().startswith(root_s):
            continue
        if ppid in snap:       # 父进程还活着：可能是另一个正在跑的实例，别动
            continue
        try:
            k = ctypes.windll.kernel32
            k.OpenProcess.restype = ctypes.c_void_p
            k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            h = k.OpenProcess(0x0001, False, pid)    # TERMINATE
            if not h:
                continue
            k.TerminateProcess(ctypes.c_void_p(h), 1)
            k.CloseHandle(ctypes.c_void_p(h))
            killed += 1
        except Exception:
            pass
    if killed and not quiet:
        print(f"[transE] 清理了 {killed} 个残留的 llama-server 进程", flush=True)
    return killed


def _clean(line: str) -> str:
    out = _WRAPPED.sub("", (line or "").strip())
    out = _GREETING.sub("", out)
    return out.strip()


class LlamaServerTranslator:
    """把 llama-server 包成和 MarianOnnxTranslator 同样的 translate() 接口。"""

    def __init__(self, spec: ModelSpec, threads: int = 8, ctx: int = 2048,
                 boot_timeout: float = 120.0, sampling: dict | None = None,
                 system: str | None = None,
                 system_prompt: str | None = None):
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
        # 采样参数与 system 变体挂在实例上：A/B 脚本改这两个字段就能换档，
        # 不用重启进程（重启一次要 1–3 秒，九组对照就要多等半分钟）。
        self.sampling = dict(default_sampling(), **(sampling or {}))
        self.system = (system or default_system()).strip().lower()
        if self.system not in SYSTEM_VARIANTS:
            self.system = "full"
        # 自定义 system：离线批量（游戏汉化）用它换掉实时那句"逐行翻译"。
        # 给了就以它为准，此时 system 变体只用于日志/统计。
        self.system_prompt = (system_prompt or "").strip() or None
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._log = None
        self._base = ""
        self.port = 0
        self._boot_timeout = boot_timeout
        self._bad: set[str] = set()     # 崩过的后端，重启时跳过
        self._fails = 0                 # 连续失败次数，防止无限重启
        self._closed = False            # close() 之后不再重启，否则留下孤儿进程

        t0 = time.perf_counter()
        self._boot_any()
        self.boot_ms = (time.perf_counter() - t0) * 1000

    # ------------------------------------------------------------------
    def _boot_any(self) -> None:
        """按优先级起一个可用后端。已经在推理时崩过的后端不再试。"""
        errors: list[str] = []
        for name, exe_dir, ngl in backends():
            if name in self._bad:
                continue
            try:
                self._boot(self.spec, exe_dir, ngl, self._boot_timeout)
                self.backend = name
                return
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                self._shutdown()
        raise RuntimeError("llama-server 各后端都起不来：\n" + "\n".join(errors))

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _reboot(self) -> bool:
        """进程没了就地重启一次。

        实测 CUDA error 会直接带走 llama-server 进程（server-cuda.log 里就是
        一行 `ggml-cuda.cu:116: CUDA error` 之后没有下文）。不重启的话这个
        引擎对象会一直失败，整屏都掉进词表兜底——用户看到的就是"翻不全"。
        崩过的后端记进 _bad，下次改走 CPU：慢，但能出结果。
        """
        if self._closed or self._fails > 2:
            return False
        if self.backend:
            self._bad.add(self.backend)
        self._shutdown()
        try:
            self._boot_any()
            return True
        except Exception:
            self._shutdown()
            return False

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
        _adopt(self._proc)
        if self._closed:
            # 关闭与启动撞车：这个进程已经没人会关，直接掐掉，别留孤儿
            proc, self._proc = self._proc, None
            _kill(proc)
            raise RuntimeError("引擎已关闭")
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

    def _system_prompt(self, lang: str) -> str:
        """按 self.system 生成 system 文本；空串表示整条消息都不发。

        行对齐那句必须留：我们的协议是"一行进、一行出"，靠它才敢按下标
        上屏。模型卡说这个模型没有默认 system_prompt 指的是它不该被当成
        通用助手来调，不是说不许约束输出格式。

        构造时给了 `system_prompt` 就直接用它（离线汉化那条路）——那边要的是
        "专业游戏本地化译者"加占位符约束，跟屏幕上取词不是一回事。
        """
        if self.system_prompt:
            return self.system_prompt
        align = ("Output exactly one line per input line, in the same order, "
                 "with no numbering, no prefixes, no quotes and no explanation.")
        if self.system == "off":
            return ""
        if self.system == "minimal":
            return f"Translate every line of the user text into {lang}. {align}"
        return (f"You are a translation engine. Translate every line of the user "
                f"text into {lang}. {align} " + self._UI_HINT)

    def _post(self, texts: list[str], target: str, fire=None) -> str:
        """发一次翻译请求。传 fire 时走 SSE 流式：每凑齐一个完整行就按
        输出顺序回调 fire(行下标, 译文)（位置对齐，批末再校验行数）。"""
        lang = LANG_NAME.get(target, "Simplified Chinese")
        n = len(texts)
        system = self._system_prompt(lang)
        messages = [{"role": "system", "content": system}] if system else []
        messages.append({"role": "user", "content": "\n".join(texts)})
        body = {
            "messages": messages,
            # max_tokens 压着 ctx 走（2048）：整屏 40 行约 300–600 个输出
            # token，1024 的上限够用；再高就会把 prompt 挤出去。
            "max_tokens": min(1024, max(64, sum(len(t) for t in texts) * 3)),
            **self.sampling,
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
        # 流式行先攒着，行数校验通过才上屏：位置对齐不可信时，错位译文既不能
        # 贴到屏幕上，也不能被上层写进缓存（补译失败就永久留在模型 scope 里）。
        pending: list[tuple[int, str]] = []
        raw = self._post(texts, target, fire=lambda i, v: pending.append((i, v)))
        lines = [_clean(line) for line in raw.splitlines() if line.strip()]
        if len(lines) != len(texts):
            # 模型多吐或少吐一行：全部标记重译。
            return [None] * len(texts)
        if fire is not None:
            for i, val in pending:
                fire(i, val)
        return lines

    # ------------------------------------------------------------------
    def _run_batch(self, texts: list[str], target: str, fire=None) -> list[str | None]:
        """一批翻译：整批走一次请求，行数不齐再并发补译。"""
        out = self._batch(texts, target, fire=fire)
        missing = [i for i, v in enumerate(out) if not v]
        if len(missing) == 1:
            i = missing[0]
            out[i] = _clean(self._post([texts[i]], target))
            if fire is not None:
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
                    if fire is not None:
                        fire(i, out[i])
        return out

    def translate(self, texts: list[str], target: str = "zh",
                  source: str = "en", on_line=None) -> list[str]:
        """on_line(i, 译文)：第 i 行就绪即回调（流式或补译）。回调可能来自
        工作线程，内部已串行化；回调异常被吞掉，不影响翻译主流程。

        server 进程崩了（CUDA error 等）就地重启一次再试，崩过的后端降级到
        下一个；进程还在只是这次请求失败，就原样重试一次。失败照旧抛异常，
        由服务层降级——但不会像以前那样一崩就永久失效。
        """
        if not texts:
            return []
        t0 = time.perf_counter()
        cb_lock = threading.Lock()
        fired: set[int] = set()

        def fire(i: int, val: str) -> None:
            if on_line is None or not val:
                return
            with cb_lock:
                # 重试/补译可能重复交付同一行：本轮每个下标最多回调一次，
                # 否则上层会重复上屏或重复写缓存。
                if i in fired:
                    return
                fired.add(i)
                try:
                    on_line(i, val)
                except Exception:
                    pass

        out: list[str | None] | None = None
        for attempt in (0, 1):
            # 只在检查/重启/计数时持 _lock；HTTP 请求在锁外发。server 本身
            # 支持并发 slot，悬停 / Lens / 文本页不该被一条整屏请求串行卡住。
            with self._lock:
                if self._closed:
                    raise RuntimeError("引擎已关闭")
                if not self._alive() and not self._reboot():
                    raise RuntimeError("llama-server 进程已退出，重启失败")
            try:
                out = self._run_batch(texts, target, fire=fire)
                with self._lock:
                    if not self._closed:
                        self._fails = 0
                break
            except Exception as exc:
                with self._lock:
                    if self._closed:
                        closed = True
                    else:
                        closed = False
                        self._fails += 1
                if closed:
                    raise RuntimeError("引擎已关闭") from exc
                if attempt == 1:
                    raise
                # 进程还活着只是这次请求失败 → 循环直接重试一次；
                # 进程死了 → 循环顶部 _alive() 为 False 触发 _reboot()
        self.last_ms = (time.perf_counter() - t0) * 1000
        return [v or "" for v in (out or [])]

    def warmup(self) -> None:
        try:
            self.translate(["Settings"], "zh")
        except Exception:
            pass

    # ------------------------------------------------------------------
    def _shutdown(self) -> None:
        """掐掉当前进程并关日志；不动 _closed（重启流程内部要复用）。"""
        proc, self._proc = self._proc, None
        _kill(proc)
        if self._log is not None:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None

    def close(self) -> None:
        # 不拿推理锁：退出/换模型时不能被在途请求卡住。并发靠 _closed 收口——
        # 在途请求失败后不会再重启，刚起来的进程由 _boot 里的检查自己掐掉。
        self._closed = True
        self._shutdown()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def load_local(spec: ModelSpec, **kw) -> LlamaServerTranslator:
    """**kw 透传给 LlamaServerTranslator（sampling / system_prompt 等）。

    离线汉化要换掉默认 system，实时链路不传就是原行为。
    """
    return LlamaServerTranslator(spec, **kw)
