"""覆盖：按行存放的纯文本（.txt / .strings / .po 风格的单行条目）。

策略是逐行独立成句，不做跨行合并——游戏脚本里的 txt 往往是
"一句一行"，合并反而破坏行号对齐。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..guard import is_translatable
from ..units import Unit
from .base import Adapter


class PlainAdapter(Adapter):
    name = "text"
    extensions = (".txt", ".strings", ".lang")

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        eol = "\r\n" if "\r\n" in raw else "\n"
        lines = raw.split(eol)
        units: list[Unit] = []
        for i, line in enumerate(lines):
            if is_translatable(line):
                units.append(Unit(file=rel, path=f"L{i}", source=line,
                                  context=f"line {i + 1}", max_len=None))
        return units, {"lines": lines, "eol": eol}

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        lines = doc["lines"]
        n = 0
        for expr, value in tr.items():
            i = int(expr[1:])
            if 0 <= i < len(lines):
                lines[i] = value
                n += 1
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(doc["eol"].join(lines), encoding="utf-8", newline="")
        return n