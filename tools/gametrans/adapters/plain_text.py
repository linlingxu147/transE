"""覆盖：按行存放的纯文本（.txt / .strings / .po 风格的单行条目）。

策略是逐行独立成句，不做跨行合并——游戏脚本里的 txt 往往是
"一句一行"，合并反而破坏行号对齐。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..encoding import read_text as read_text_detected
from ..encoding import write_text as write_text_detected
from ..guard import is_translatable
from ..units import Unit
from .base import Adapter


class PlainAdapter(Adapter):
    name = "text"
    extensions = (".txt", ".strings", ".lang")
    # .strings 与 AppleStringsAdapter 共享扩展名。本适配器是"逐行文本"的
    # 兜底，不支持嗅探（sniff 默认 0）：Apple 适配器 sniff 命中时优先于它，
    # 未命中时按注册顺序仍是它——保证老 .strings 行为不变。

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        raw = tf.text
        eol = tf.eol
        lines = raw.split(eol)
        units: list[Unit] = []
        for i, line in enumerate(lines):
            if is_translatable(line):
                units.append(Unit(file=rel, path=f"L{i}", source=line,
                                  context=f"line {i + 1}", max_len=None))
        return units, {"lines": lines, "eol": eol, "tf": tf}

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        lines = doc["lines"]
        n = 0
        for expr, value in tr.items():
            i = int(expr[1:])
            if 0 <= i < len(lines):
                lines[i] = value
                n += 1
        out.parent.mkdir(parents=True, exist_ok=True)
        joined = doc["eol"].join(lines)
        tf = doc.get("tf")
        if tf is not None:
            write_text_detected(out, tf, joined)
        else:
            out.write_text(joined, encoding="utf-8", newline="")
        return n