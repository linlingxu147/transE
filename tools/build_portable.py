"""组装 transE 免安装便携包（Windows x64）。

用法：python tools/build_portable.py
输出：项目根目录下的 transE-portable/，再自行压缩分发。

依赖本地 conda 基础解释器（默认 E:\\anaconda）与已下载的模型
（%LOCALAPPDATA%\\transE\\models）。换机器时可改下面的路径常量。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "transE-portable"
BASE = Path(os.environ.get("TRANSE_BASE_PYTHON", "E:/anaconda"))
MODELS = Path(os.environ.get("TRANSE_MODELS_SRC")
              or (Path(os.environ.get("LOCALAPPDATA", "")) / "transE" / "models"))

# conda 的 _ssl / _lzma / _sqlite3 / _bz2 / _ctypes 分别依赖这些，
# 它们在 Library/bin 而不在 DLLs 里，光搬 DLLs 会导入失败。
EXTRA_DLLS = (
    "ffi.dll", "libcrypto-3-x64.dll", "libssl-3-x64.dll",
    "liblzma.dll", "sqlite3.dll", "libbz2.dll",
)


def ignore_cache(dirpath, names):
    return {n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))}


def ignore_stdlib(dirpath, names):
    return ignore_cache(dirpath, names) | {"site-packages"}


def ignore_logs(dirpath, names):
    return ignore_cache(dirpath, names) | {n for n in names if n.endswith(".log")}


def cp(src: Path, dst: Path, ignore=None):
    if src.is_dir():
        shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)
    elif src.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    else:
        raise FileNotFoundError(src)


def write_text(path: Path, text: str, crlf: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\r\n" if crlf else "\n") as f:
        f.write(text)


RUN_BAT = """@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem 便携包：运行时、依赖和模型全部在包内，不读系统 Python 与用户目录
set "PYTHONPATH=%~dp0deps"
set "TRANSE_MODELS_DIR=%~dp0models"
set "TRANSE_LLAMA_DIR=%~dp0tools\\llama"

if not exist "%~dp0runtime\\python.exe" (
    echo [错误] 缺少 runtime\\python.exe，便携包不完整
    pause
    exit /b 1
)

echo 启动 transE 便携版 ...
"%~dp0runtime\\python.exe" -m app
if errorlevel 1 pause
endlocal
"""

README_PORTABLE = """transE 便携版（Windows 10/11 64 位）
========================================

【怎么用】
1. 把整个 transE-portable 文件夹解压/复制到任意位置（盘符随意）。
2. 双击 run.bat 启动。首次启动会加载包内模型，不需要联网下载。
3. 用完后直接关闭窗口；缓存写在包内 data/ 里，整个文件夹拷走即迁移。

【内含什么】
- runtime/   Python 3.13 运行时（含 conda 缺的 ffi/ssl/sqlite 等 DLL）
- deps/      全部第三方依赖（PySide6 / ONNX / CTranslate2 / PyAV 等）
- app/       程序源码
- models/    已下载的翻译 / 语音 / 声纹模型（约 3.3 GB）
- tools/llama/  llama.cpp 的 CUDA 与 CPU 两套后端
- extension/ 浏览器插件，Chrome/Edge 可用「加载已解压的扩展程序」安装

【注意】
- 必须保持目录结构，不要单独移动 app 或 models。
- CUDA 后端需要 NVIDIA 显卡和驱动；没有显卡会自动退回 CPU，速度慢但能用。
- 未做代码签名，Windows SmartScreen 可能提示，选「仍要运行」。
- 屏幕覆盖层在独占全屏游戏里看不到；把游戏改成无边框窗口或窗口化全屏。
- 麦克风权限：Windows 设置 > 隐私和安全 > 麦克风 > 允许桌面应用访问。
- 本包不含云端 LLM 密钥；如需使用，在程序「模型」页自行配置。

【重新打包】
在项目源目录执行 python tools/build_portable.py，会重建 transE-portable/。
"""


def main():
    if not BASE.exists():
        raise SystemExit(f"基础解释器目录不存在：{BASE}（可用 TRANSE_BASE_PYTHON 覆盖）")
    if not MODELS.exists():
        raise SystemExit(f"模型目录不存在：{MODELS}（可用 TRANSE_MODELS_SRC 覆盖）")

    if OUT.exists():
        print(f"清空旧输出：{OUT}")
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    # 1. 独立 Python 运行时：exe + DLL + 标准库
    rt = OUT / "runtime"
    for name in ("python.exe", "python3.dll", "python313.dll", "concrt140.dll"):
        cp(BASE / name, rt / name)
    cp(BASE / "DLLs", rt / "DLLs", ignore_cache)
    for name in EXTRA_DLLS:
        cp(BASE / "Library" / "bin" / name, rt / "DLLs" / name)
    cp(BASE / "Lib", rt / "Lib", ignore_stdlib)

    # 2. 第三方依赖：直接从 .venv 的 site-packages 搬，不再依赖 venv 机制
    cp(ROOT / ".venv" / "Lib" / "site-packages", OUT / "deps", ignore_cache)

    # 3. 程序与工具
    cp(ROOT / "app", OUT / "app", ignore_cache)
    cp(ROOT / "tools" / "llama", OUT / "tools" / "llama", ignore_cache)
    cp(ROOT / "tools" / "gametrans", OUT / "tools" / "gametrans", ignore_cache)
    cp(ROOT / "extension", OUT / "extension", ignore_cache)
    for name in ("settings.json", "README.md", "DESIGN.md", "requirements.txt"):
        cp(ROOT / name, OUT / name)
    cp(ROOT / "docs", OUT / "docs", ignore_cache)
    (OUT / "data").mkdir()

    # 4. 模型（日志不打包）
    cp(MODELS, OUT / "models", ignore_logs)

    # 5. 启动器与说明。run.bat 必须 CRLF，否则 cmd 会把 cd /d 拆碎。
    write_text(OUT / "run.bat", RUN_BAT, crlf=True)
    write_text(OUT / "使用说明.txt", README_PORTABLE)

    # 清理本次实验留下的临时目录
    shutil.rmtree(ROOT / ".workbuddy" / "_ptest", ignore_errors=True)

    for d in sorted(OUT.iterdir()):
        if d.is_dir():
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1048576
            print(f"{d.name:12s} {size:8.1f} MB")
    total = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file()) / 1048576
    print(f"\n完成：{OUT}  总计 {total / 1024:.2f} GB")


if __name__ == "__main__":
    main()
