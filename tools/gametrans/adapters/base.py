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

    # 同一扩展名可能有多种格式（典型：.strings 既可能是逐行文本，
    # 也可能是 Apple 的 `"key" = "value";`）。sniff 读内容给出 0..100 的
    # 置信度，pick() 在多个候选间按它排序。默认 0 = 不参与区分，
    # 保证只注册单一适配器的扩展名行为完全不变。
    sniffable = False

    def match(self, path: Path) -> bool:
        return path.suffix.lower() in self.extensions

    def sniff(self, path: Path) -> int:
        """返回本适配器对文件格式的置信度（0-100）。

        实现应捕获所有异常并返回 0——嗅探失败不能拖垮抽取，
        此时回退到注册顺序，行为与改造前一致。
        """
        return 0

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        """返回 (单元列表, 内存文档句柄)。句柄可以是任意对象，回写时原样传回。"""
        raise NotImplementedError

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        """把译文按 path 写回 doc 并落盘，返回成功写入条数。"""
        raise NotImplementedError