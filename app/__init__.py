"""transE —— 桌面端实时屏幕翻译。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

__version__ = "0.1.0"

# ---------------------------------------------------------------- BLAS 线程
# 这台机器（i7-14650HX，24 逻辑核）上 numpy 一 import 就 abort：
#   OpenBLAS error: Memory allocation still failed after 10 retries, giving up.
# 系统还有 13 GB 空闲，不是真没内存——是 OpenBLAS 按逻辑核数
# 每线程铺一块工作缓存，24 份一次性要，分配器直接失败。
# 本工具真正吃 BLAS 的只有小矩阵（声纹/向量检索），线程数压到 8
# 对速度没有可感知影响，反而少跟 UI 线程抢核。
# 放在包初始化里而不是 run.bat：python -m app、脚本、测试、打包都经过这里，
# 只要晚于 numpy 的 import 就晚了（原生 abort 抓不住）。
_BLAS_THREADS = str(min(8, os.cpu_count() or 4))
for _key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
             "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_key, _BLAS_THREADS)

# ---------------------------------------------------------------- vendored UI
# UI Automation（悬停取词）与 Windows.Media.Ocr（Lens 快车道）依赖的纯
# Python 包 + WinRT 投影不在 requirements 里，而是随仓库放在 app/vendor。
# 在这里挂到 sys.path 最前：产品运行、单测、PyInstaller 打包共用同一份。
_VENDOR = Path(__file__).resolve().parent / "vendor"
if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))
