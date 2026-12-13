"""集中日志。

为什么需要这一层：`app/` 里有几十处 `except Exception: pass`，用户遇到
问题时能提供的只有"没反应"。日志落到 `data/logs/transE.log`（2 MB 轮转、
留 3 份），把未捕获异常（主线程与工作线程）一并接进来，出问题至少能要
一份日志看。日志本身写不出来（只读介质 / 无权限）时降级为无日志，绝不让
它拖垮启动。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT_NAME = "transE"

# 测试要能改目录，否则会在仓库里留 data/logs/
_DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data" / "logs"
MAX_BYTES = 2 * 1024 * 1024
BACKUPS = 3

_ready = False
_handler: logging.Handler | None = None


def log_dir() -> Path:
    return Path(os.environ.get("TRANSE_LOG_DIR") or _DEFAULT_DIR)


def get_logger(name: str = "") -> logging.Logger:
    """取子 logger：`get_logger("download")` → `transE.download`。"""
    return logging.getLogger(f"{ROOT_NAME}.{name}" if name else ROOT_NAME)


def _install_hooks() -> None:
    """未捕获异常也要进日志——崩溃现场是唯一复现不了的证据。"""
    prev_hook = sys.excepthook

    def hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            prev_hook(exc_type, exc, tb)
            return
        get_logger("crash").critical("未捕获异常", exc_info=(exc_type, exc, tb))
        prev_hook(exc_type, exc, tb)

    sys.excepthook = hook

    def thread_hook(args):
        if issubclass(args.exc_type, SystemExit):
            return
        name = getattr(args.thread, "name", "?")
        get_logger("crash").critical(
            "线程 %s 崩溃", name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = thread_hook


def setup_logging(level: int = logging.INFO, console: bool = False) -> logging.Logger:
    """幂等初始化；重复调用只返回同一个 logger。"""
    global _ready, _handler
    root = logging.getLogger(ROOT_NAME)
    if _ready:
        return root
    _ready = True
    root.setLevel(level)
    # 不往上冒泡：这层是应用自己的根，再往上是宿主（pytest / 打包器）的
    # 根 logger，冒上去会重复打印，还会把我们不想外泄的内部报错混进别人
    # 的输出里。
    root.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    try:
        d = log_dir()
        d.mkdir(parents=True, exist_ok=True)
        # 不用 delay=True：文件在 setup 阶段就打开，权限/磁盘问题当场暴露，
        # 否则第一次写日志时才炸，logging 只能往 stderr 打一句 "--- Logging
        # error ---"（GUI 版根本没有 stderr）。
        _handler = RotatingFileHandler(
            d / "transE.log", maxBytes=MAX_BYTES, backupCount=BACKUPS,
            encoding="utf-8")
        _handler.setFormatter(fmt)
        root.addHandler(_handler)
    except OSError:
        _handler = None      # 无权限就静默降级，不能让日志影响启动

    if console:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    _install_hooks()
    return root


def reset_for_tests() -> None:
    """测试用：摘掉 handler 并把 _ready 复位，便于换目录重开。"""
    global _ready, _handler
    root = logging.getLogger(ROOT_NAME)
    for h in list(root.handlers):
        root.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    _handler = None
    _ready = False
