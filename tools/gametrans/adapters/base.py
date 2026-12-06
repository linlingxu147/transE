"""适配器契约：一种格式一个文件，只做抽取与回写，不碰翻译。

新增游戏格式 = 新增一个适配器 + 在 REGISTRY 里登记，翻译核心完全不用改。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..units import Unit


class Adapter:
    name = "base"
    extensions: tuple[str, ...] = ()

    def match(self, path: Path) -> bool:
        return path.suffix.lower() in self.extensions

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        """返回 (单元列表, 内存文档句柄)。句柄可以是任意对象，回写时原样传回。"""
        raise NotImplementedError

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        """把译文按 path 写回 doc 并落盘，返回成功写入条数。"""
        raise NotImplementedError