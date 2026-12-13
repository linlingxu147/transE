"""打包产物里的 settings.json 只能来自 settings.example.json。

开发机的 settings.json 含 api_key、窗口坐标与 HWND，不能随包分发。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import build_portable  # noqa: E402
from tools import make_source_zip as msz  # noqa: E402

DEV_SETTINGS = {
    "api_key": "sk-dev-secret",
    "mini_x": 1234,
    "mini_y": 567,
    "voice_type_window": "123456",
    "local_model": "dev-only-model",
}
EXAMPLE_SETTINGS = {
    "api_key": "",
    "mini_x": None,
    "mini_y": None,
    "voice_type_window": "",
    "local_model": "",
    "bridge_enabled": False,
}


def _fake_root(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "settings.json").write_text(json.dumps(DEV_SETTINGS), encoding="utf-8")
    (root / "settings.example.json").write_text(
        json.dumps(EXAMPLE_SETTINGS), encoding="utf-8")
    for name in ("README.md", "DESIGN.md"):
        (root / name).write_text("x", encoding="utf-8")
    for d in ("extension", "docs", "tools/llama"):
        (root / d).mkdir(parents=True)


class TestPortableSettings(unittest.TestCase):
    def test_packaged_settings_come_from_example(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _fake_root(root)
            cfg = build_portable.packaged_settings(root)

        self.assertEqual(cfg["api_key"], "")
        self.assertIsNone(cfg["mini_x"])
        self.assertEqual(cfg["voice_type_window"], "")
        self.assertEqual(cfg["local_model"], build_portable.BASE_MODELS[0])


class TestSourceZipWeights(unittest.TestCase):
    """源码包不能带模型权重：lab/v2/models 里有 1.8GB 的 gguf。"""

    def test_iter_files_skips_model_weights(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for d in msz.INCLUDE_ROOTS:
                (root / d).mkdir()
            for name in msz.ROOT_FILES:
                (root / name).write_text("x", encoding="utf-8")
            (root / "lab" / "v2" / "models").mkdir(parents=True)
            (root / "lab" / "v2" / "models" / "PaddleOCR-VL-1.5.gguf").write_bytes(b"\0")
            (root / "lab" / "stray.gguf").write_bytes(b"\0")
            (root / "lab" / "keep.py").write_text("x", encoding="utf-8")
            with mock.patch.object(msz, "ROOT", root):
                names = {rel for _, rel in msz.iter_files()}

        self.assertNotIn("lab/v2/models/PaddleOCR-VL-1.5.gguf", names)
        self.assertNotIn("lab/stray.gguf", names)
        self.assertIn("lab/keep.py", names)

    def test_check_flags_model_weights(self):
        names = {f"{msz.NAME}/{name}" for name in msz.REQUIRED}
        names.add(f"{msz.NAME}/lab/v2/models/PaddleOCR-VL-1.5.gguf")
        with self.assertRaises(RuntimeError) as ctx:
            msz.check(names)
        self.assertIn("排除项", str(ctx.exception))


class TestBridgePackaging(unittest.TestCase):
    """扩展装完必须连得上：包内桥接默认开启，且自带独立启动器。"""

    def test_packaged_settings_enable_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _fake_root(root)
            cfg = build_portable.packaged_settings(root)

        self.assertTrue(cfg["bridge_enabled"])

    def test_portable_writes_bridge_launcher(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            build_portable.write_launchers(out)
            bat = (out / "run_bridge.bat").read_bytes()

        self.assertIn(b"\r\n", bat)
        text = bat.decode("utf-8")
        self.assertIn("runtime\\python.exe", text)
        self.assertIn("-m app.bridge", text)


class TestBridgeFlag(unittest.TestCase):
    def test_bridge_flag_runs_standalone_bridge_without_gui(self):
        from app import bridge as bridge_mod
        from app import main as main_mod

        with mock.patch.object(bridge_mod, "main", return_value=7) as bridge_main, \
                mock.patch.object(main_mod, "QApplication",
                                  side_effect=AssertionError("不该启动 GUI")):
            self.assertEqual(main_mod.main(["--bridge"]), 7)
        bridge_main.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
