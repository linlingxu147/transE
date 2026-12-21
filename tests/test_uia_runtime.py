"""UIA 运行时回归：可写 gen 目录优先，UIA 真能加载。

背景（2026-12-16）：Windows 更新改了 UIAutomationCore.dll 的 mtime，vendor 里
随仓库带的 comtypes 包装被 _check_version 判过期（Typelib different than
module）；comtypes 重新生成到 data/comtypes 又被 vendor 旧文件挡住（它只把
gen_dir 追加在 comtypes.gen.__path__ 末尾），结果悬停取词和事件通道静默失效。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.uia_text import DATA, configure_comtypes  # noqa: E402


class TestComtypesGenPath(unittest.TestCase):
    def test_writable_gen_dir_first_in_comtypes_gen_path(self):
        import comtypes.client
        import comtypes.gen as gen_pkg

        configure_comtypes()
        gen = str(DATA / "comtypes")
        self.assertEqual(comtypes.client.gen_dir, gen)
        self.assertEqual(list(gen_pkg.__path__)[0], gen,
                         "可写 gen 目录必须排在 comtypes.gen.__path__ 最前")

    def test_uia_reader_initializes(self):
        from app.uia_text import UiaTextReader

        # 过期包装会在这里抛 ImportError: Typelib different than module
        reader = UiaTextReader()
        self.assertTrue(callable(reader.read_at))


if __name__ == "__main__":
    unittest.main()