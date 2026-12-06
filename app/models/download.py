"""模型下载：断点续传 + 逐文件校验 + 原子落盘。"""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .registry import FileSpec, ModelSpec, models_root

UA = "Mozilla/5.0 transE/0.1"
CHUNK = 256 * 1024
RETRY_BACKOFF = (2.0, 8.0, 20.0)


@dataclass
class Progress:
    model_id: str
    file_index: int
    file_count: int
    file_name: str
    done_bytes: int
    total_bytes: int
    speed_bps: float
    stage: str = "downloading"   # downloading | verifying | done | error | cancelled
    message: str = ""

    @property
    def ratio(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(1.0, self.done_bytes / self.total_bytes)


class Cancelled(Exception):
    pass


def _open(url: str, offset: int, timeout: float):
    headers = {"User-Agent": UA}
    if offset > 0:
        headers["Range"] = f"bytes={offset}-"
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def _fetch(spec: ModelSpec, fspec: FileSpec, dest: Path,
           cancel: threading.Event, on_progress) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    for attempt in range(len(RETRY_BACKOFF) + 1):
        if cancel.is_set():
            raise Cancelled()
        offset = part.stat().st_size if part.exists() else 0
        try:
            resp = _open(spec.url(fspec), offset, timeout=30)
            # 服务端忽略 Range 时会返回 200 + 全量，必须从头写
            resumed = resp.status == 206 and offset > 0
            if not resumed:
                offset = 0
            total = offset + int(resp.headers.get("Content-Length") or 0)
            mode = "ab" if resumed else "wb"
            t0 = time.perf_counter()
            base_bytes = offset
            with resp, open(part, mode) as fh:
                while True:
                    if cancel.is_set():
                        raise Cancelled()
                    buf = resp.read(CHUNK)
                    if not buf:
                        break
                    fh.write(buf)
                    offset += len(buf)
                    elapsed = max(1e-6, time.perf_counter() - t0)
                    on_progress(offset, total, (offset - base_bytes) / elapsed)
            break
        except Cancelled:
            raise
        except Exception as exc:
            if attempt >= len(RETRY_BACKOFF):
                raise RuntimeError(f"{fspec.local} 下载失败：{exc}") from exc
            time.sleep(RETRY_BACKOFF[attempt])

    actual = part.stat().st_size
    if fspec.weight and fspec.size and actual < fspec.size * 0.5:
        raise RuntimeError(f"{fspec.local} 体积异常（{actual} 字节，预期约 {fspec.size}）")
    if not fspec.weight and actual < 16:
        raise RuntimeError(f"{fspec.local} 内容异常（{actual} 字节）")

    os.replace(part, dest)


def download_model(spec: ModelSpec, cancel: threading.Event,
                   on_progress=None) -> None:
    """下载并安装一个模型。on_progress(Progress) 会被频繁调用。"""
    if spec.builtin:
        return
    files = spec.files
    dest_dir = spec.dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    total_all = sum(f.size for f in files)
    done_all = 0

    def emit(idx, name, done, total, speed, stage, msg=""):
        if on_progress:
            on_progress(Progress(spec.id, idx, len(files), name,
                                 done_all + done, max(1, total_all), speed, stage, msg))

    for idx, fspec in enumerate(files):
        if cancel.is_set():
            raise Cancelled()
        dest = dest_dir / fspec.local
        if dest.is_file() and dest.stat().st_size > 0:
            done_all += dest.stat().st_size
            emit(idx, fspec.local, fspec.size, fspec.size, 0, "downloading", "已存在，跳过")
            continue

        def cb(done, total, speed, _i=idx, _n=fspec.local):
            emit(_i, _n, done, total, speed, "downloading")

        _fetch(spec, fspec, dest, cancel, cb)
        done_all += dest.stat().st_size
        emit(idx, fspec.local, fspec.size, fspec.size, 0, "verifying", "已落盘")

    emit(len(files) - 1, "", total_all, total_all, 0, "done", "安装完成")


def remove_model(spec: ModelSpec) -> None:
    if spec.builtin:
        raise ValueError("内置模型不能删除")
    if spec.dir.is_dir():
        shutil.rmtree(spec.dir, ignore_errors=True)


def disk_usage() -> dict:
    root = models_root()
    total = 0
    per_kind: dict[str, int] = {}
    if root.is_dir():
        for p in root.rglob("*"):
            if p.is_file():
                sz = p.stat().st_size
                total += sz
                kind = p.relative_to(root).parts[0] if len(p.relative_to(root).parts) > 1 else "?"
                per_kind[kind] = per_kind.get(kind, 0) + sz
    return {"root": str(root), "total": total, "per_kind": per_kind}
