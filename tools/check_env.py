"""源码包安装后的环境自检。

由 setup.bat 在依赖安装完成后调用；也可以手动运行：
    .venv\\Scripts\\python.exe tools\\check_env.py

检查 Python 3.13 x64、关键依赖（含 app/vendor 里的 winrt / uiautomation /
comtypes）、data/models 目录、settings.json 与模型目录提示。退出码 0 表示通过。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    fails: list[str] = []
    print("== transE 环境自检 ==")
    print(f"项目目录：{ROOT}")
    print(f"Python：{sys.version.split()[0]}  ({sys.executable})")

    if sys.version_info[:2] != (3, 13):
        fails.append(f"需要 Python 3.13.x，当前 {sys.version.split()[0]}")
    if sys.maxsize <= 2**32:
        fails.append("需要 64 位 Python，当前是 32 位")

    vendor = ROOT / "app" / "vendor"
    if not vendor.is_dir():
        fails.append(f"缺少依赖目录：{vendor}")

    # app/__init__.py 会把 app/vendor 插进 sys.path；先 import app 验证包结构
    try:
        import app  # noqa: F401

        print(f"app 包：{app.__file__}")
    except Exception as exc:
        fails.append(f"import app 失败：{type(exc).__name__}: {exc}")

    modules = [
        ("PySide6", "Qt 界面"),
        ("PySide6.QtWidgets", "Qt Widgets"),
        ("numpy", "数值计算"),
        ("cv2", "OpenCV 图像处理"),
        ("onnxruntime", "ONNX Runtime"),
        ("rapidocr_onnxruntime", "RapidOCR"),
        ("ctranslate2", "CTranslate2"),
        ("uiautomation", "UI Automation（悬停取词）"),
        ("comtypes.client", "COM（UI Automation）"),
        ("winrt.windows.globalization", "WinRT 全球化"),
        ("winrt.windows.media.ocr", "Windows OCR"),
        ("winrt.windows.graphics.imaging", "WinRT Imaging"),
        ("winrt.windows.storage.streams", "WinRT Streams"),
    ]
    for name, label in modules:
        try:
            mod = __import__(name, fromlist=["*"])
            ver = getattr(mod, "__version__", "") or ""
            print(f"  [OK] {name}" + (f"  {ver}" if ver else "") + f"  ({label})")
        except Exception as exc:
            fails.append(f"import {name} 失败：{type(exc).__name__}: {exc}")

    # 关键项目模块：覆盖 Windows OCR、悬停取词、Lens 与主入口
    for name in ("app.win_ocr", "app.hover", "app.lens", "app.main"):
        try:
            __import__(name)
            print(f"  [OK] {name}")
        except Exception as exc:
            fails.append(f"import {name} 失败：{type(exc).__name__}: {exc}")

    # UIA 实时探针：光 import 成功看不出问题——comtypes 包装过期要等第一次
    # GetModule 才报 "Typelib different than module"，这里真建一次 UIA 对象验证。
    try:
        from app.uia_text import configure_comtypes

        configure_comtypes()
        import comtypes.client

        uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        uia = comtypes.client.CreateObject(
            uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        walker = uia.ControlViewWalker
        child = walker.GetFirstChildElement(uia.GetRootElement())
        count = 0
        while child and count < 200:        # 末尾返回的是空指针对象，靠真值判停
            count += 1
            child = walker.GetNextSiblingElement(child)
        print(f"  [OK] UI Automation 实时探针（顶层窗口 {count} 个）")
        if count == 0:
            fails.append("UI Automation 实时探针没枚举到任何顶层窗口")
    except Exception as exc:
        fails.append(f"UI Automation 不可用：{type(exc).__name__}: {exc}")

    for name in ("data", "models"):
        path = ROOT / name
        try:
            path.mkdir(exist_ok=True)
            if not os.access(path, os.W_OK):
                raise OSError("目录不可写")
            print(f"  [OK] {name}/ 可写")
        except Exception as exc:
            fails.append(f"目录 {name}/ 不可用：{exc}")

    if (ROOT / "settings.json").is_file():
        print("  [OK] settings.json 已存在")
    else:
        fails.append("settings.json 缺失（应由 setup.bat 从 settings.example.json 生成）")

    # 模型不自动下载：只报告默认位置和已发现的权重，提示用户放置
    try:
        from app.models.registry import models_root

        mroot = models_root()
        print(f"模型目录：{mroot}")
        weights = []
        if mroot.is_dir():
            weights = [
                p for p in mroot.rglob("*")
                if p.is_file() and p.suffix.lower() in {".gguf", ".onnx", ".bin"}
            ]
        if weights:
            print(f"  已发现 {len(weights)} 个模型权重文件")
        else:
            print("  尚未发现模型权重；首次使用请在程序「模型」页下载"
                  "（推荐 OPUS-MT int8，约 123 MB），或按 README 手动放置")
    except Exception as exc:
        print(f"  [警告] 无法读取模型目录：{type(exc).__name__}: {exc}")

    print()
    if fails:
        print("[失败] 环境自检未通过：")
        for message in fails:
            print(f"  - {message}")
        print("请根据上面的报错处理后重新运行 setup.bat。")
        return 1
    print("[通过] Python、关键依赖、目录与配置均就绪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
