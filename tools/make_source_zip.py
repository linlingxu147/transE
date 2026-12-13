"""打源码分发包：只收源码与构建脚本，排除环境、产物和缓存。

用法：
    .venv\\Scripts\\python.exe tools\\make_source_zip.py

输出：transE-src-YYYYMMDD.zip（顶层目录同名）。包内包含 setup.bat、
settings.example.json 和 tools/check_env.py，解压后双击 setup.bat 即可建环境。
真实 settings.json、.venv、dist、build、data、models 与 lab 大件不会入包。

为什么收 tools/llama/bin 却不收 bin-cuda：
默认模型 hymt3-1.8b-q4 的 runtime 是 llama_server，没有 llama-server.exe 就
起不来；bin/（CPU 后端，约 65 MB）是"能不能跑"的底线，必须随包走。
bin-cuda/ 约 808 MB，只有 NVIDIA 显存加速才用得上，按 README 另行放置。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
NAME = f"transE-src-{dt.date.today():%Y%m%d}"
DST = ROOT / f"{NAME}.zip"

INCLUDE_ROOTS = ("app", "tests", "tools", "docs", "extension", "lab")
ROOT_FILES = (
    ".gitignore", "README.md", "DESIGN.md", "requirements.txt",
    "run.bat", "run_bridge.bat", "setup.bat", "settings.example.json",
)
EXCLUDE_PREFIXES = (
    "tools/llama/bin-cuda",
    "lab/models",
    "lab/v2/models",
    "lab/edge_profile",
    "lab/edge_plain_profile",
)
EXCLUDE_DIR_NAMES = {"__pycache__", ".pytest_cache"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".log", ".db", ".zip", ".pma", ".lnk", ".tmp",
                    ".gguf"}

REQUIRED = (
    "app/main.py",
    "app/lens.py",
    "app/hover.py",
    "app/win_ocr.py",
    "app/uia_text.py",
    "app/vendor/winrt/_winrt.cp313-win_amd64.pyd",
    "tools/llama/bin/llama-server.exe",
    "tools/llama/bin/llama-server-impl.dll",
    "tools/llama/bin/llama.dll",
    "tools/check_env.py",
    "tools/make_source_zip.py",
    "README.md",
    "DESIGN.md",
    "requirements.txt",
    "setup.bat",
    "settings.example.json",
    "lab/RESEARCH.md",
    "lab/bench.py",
    "extension/manifest.json",
)
FORBIDDEN_EXACT = {"settings.json"}
FORBIDDEN_PREFIXES = (
    ".git/", ".venv/", "dist/", "build/", "installer/", "data/", "models/",
    "tools/llama/bin-cuda/", "lab/models/", "lab/v2/models/", "lab/edge_profile/",
    "lab/edge_plain_profile/", "transE-portable/", "transE-portable-basic/",
)


def iter_files() -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    for root in INCLUDE_ROOTS:
        base = ROOT / root
        if not base.is_dir():
            raise FileNotFoundError(f"缺少源码目录：{base}")
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT).as_posix()
            if any(rel == prefix or rel.startswith(prefix + "/")
                   for prefix in EXCLUDE_PREFIXES):
                continue
            if any(part in EXCLUDE_DIR_NAMES for part in path.parts):
                continue
            if path.suffix.lower() in EXCLUDE_SUFFIXES:
                continue
            files.append((path, rel))
    for name in ROOT_FILES:
        path = ROOT / name
        if not path.is_file():
            raise FileNotFoundError(f"缺少根目录文件：{path}")
        files.append((path, name))
    return sorted(files, key=lambda item: item[1])


def check(arc_names: set[str]) -> None:
    root = f"{NAME}/"
    outside = [name for name in arc_names if not name.startswith(root)]
    if outside:
        raise RuntimeError(f"源码包存在顶层目录之外的条目：{outside[:8]}")

    # Checks describe paths inside the package; strip the single top folder.
    names = {name[len(root):] for name in arc_names}

    missing = [name for name in REQUIRED if name not in names]
    if missing:
        raise RuntimeError(f"源码包缺少关键文件：{missing}")

    bad = []
    for name in names:
        if name in FORBIDDEN_EXACT:
            bad.append(name)
            continue
        if name.endswith("/"):
            continue
        if any(name == prefix.rstrip("/") or name.startswith(prefix)
               for prefix in FORBIDDEN_PREFIXES):
            bad.append(name)
            continue
        if any(part in EXCLUDE_DIR_NAMES for part in name.split("/")):
            bad.append(name)
        elif Path(name).suffix.lower() in EXCLUDE_SUFFIXES:
            bad.append(name)
    if bad:
        raise RuntimeError(f"源码包混入排除项：{bad[:8]}（共 {len(bad)} 个）")

    example = json.loads((ROOT / "settings.example.json").read_text("utf-8"))
    for key in ("api_key",):
        if example.get(key):
            raise RuntimeError(f"settings.example.json 的 {key} 必须为空")
    if example.get("mini_x") is not None or example.get("mini_y") is not None:
        raise RuntimeError("settings.example.json 不应包含本机窗口坐标")

    bat = (ROOT / "setup.bat").read_bytes()
    if not bat.startswith(b"@echo off") or b"\r\n" not in bat:
        raise RuntimeError("setup.bat 必须是 CRLF 行尾的 cmd 脚本")
    if (ROOT / "run.bat").read_bytes().count(b"\r\n") == 0:
        raise RuntimeError("run.bat 必须是 CRLF 行尾")
    # setup.bat is GBK/cp936 for the Chinese Windows console; parsing it as
    # UTF-8 would reject the file even though cmd runs it correctly.
    setup_text = bat.decode("gbk")
    for token in ("tools\\check_env.py", "settings.example.json",
                  "--run", "TRANSE_MODELS_DIR"):
        if token not in setup_text:
            raise RuntimeError(f"setup.bat 缺少关键流程：{token}")
    readme = (ROOT / "README.md").read_text("utf-8")
    if "## 源码包安装" not in readme:
        raise RuntimeError("README.md 缺少「源码包安装」章节")


def main() -> int:
    files = iter_files()
    print(f"打包 {len(files)} 个文件 -> {DST}")
    with ZipFile(DST, "w", compression=ZIP_DEFLATED,
                 compresslevel=6, allowZip64=True) as archive:
        for path, rel in files:
            archive.write(path, f"{NAME}/{rel}")
        # 空 models/ 占位，方便把自备模型放进源码目录（仍以 TRANSE_MODELS_DIR 为准）
        info = ZipInfo(f"{NAME}/models/")
        info.external_attr = (0o40775 << 16) | 0x10
        archive.writestr(info, b"")

    with ZipFile(DST) as archive:
        bad = archive.testzip()
        if bad:
            raise RuntimeError(f"压缩包 CRC 校验失败：{bad}")
        names = set(archive.namelist())
        check(names)
        print(f"CRC 通过，关键文件与排除项检查通过，条目 {len(names)} 个")

    size = DST.stat().st_size
    print(f"完成：{DST}  {size / 1048576:.2f} MB  {size} bytes")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
