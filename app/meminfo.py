"""可用提交内存。

Windows 的「提交」是硬上限：物理内存 + 页面文件。空闲物理内存看着还有十几 GB，
提交余量却可能只剩一两 GB——这时 onnxruntime / OpenBLAS 一次分配失败不会抛
Python 异常，而是直接 abort 掉整个进程（任务管理器里就是一闪而过）。

所以加载任何模型、预热任何声纹之前先问一句「够不够」，不够就跳过并说明，
不要用一次原生崩溃去换答案。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def avail_commit_mb() -> int:
    """还能提交多少 MB。取 ullAvailPageFile——它就是剩下的提交额度。"""
    st = _MemoryStatusEx()
    st.dwLength = ctypes.sizeof(_MemoryStatusEx)
    try:
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return 1 << 20          # 读不到就当充足，别拿监测失败挡住用户
    except Exception:
        return 1 << 20
    return int(st.ullAvailPageFile // (1024 * 1024))


def enough(need_mb: int) -> bool:
    return avail_commit_mb() >= need_mb
