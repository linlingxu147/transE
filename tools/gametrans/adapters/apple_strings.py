"""Apple .strings 本地化文件适配器（".key" = "value";）。

iOS/macOS 与部分跨平台引擎用这种格式，和「逐行纯文本 .strings」同名不同义：
    "Start Game" = "Start Game";
    /* Comment */
    "Gold" = "Gold: %@";

与 PlainAdapter 共享 `.strings` 扩展名，靠 sniff 区分：
出现 `=` 与 `;` 且带引号的赋值行多，判为 Apple 格式（高置信度）；
否则 PlainAdapter 生效（逐行）。这样老的逐行 .strings 行为完全不变。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..encoding import read_text as read_text_detected
from ..guard import is_translatable
from ..units import Unit
from ._span import SpanHandle, Unitted, apply_spans, unescape_body
from .base import Adapter

# "lhs" = "rhs";  —— rhs 是译文（或原文，取决于文件是源还是译文）
_PAIR = re.compile(r'^\s*"((?:[^"\\]|\\.)*)"\s*=\s*"((?:[^"\\]|\\.)*)"\s*;\s*$')


class AppleStringsAdapter(Adapter):
    name = "apple_strings"
    extensions = (".strings",)
    sniffable = True

    def sniff(self, path: Path) -> int:
        try:
            text = path.read_bytes()[:16384].decode("utf-8", "replace")
        except OSError:
            return 0
        pairs = sum(bool(_PAIR.match(ln)) for ln in text.splitlines())
        return min(100, pairs * 30) if pairs else 0

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        text = tf.text
        lines = text.splitlines(keepends=True)
        starts: list[int] = []
        pos = 0
        for ln in lines:
            starts.append(pos)
            pos += len(ln)
        units: list[Unit] = []
        spans: list[Unitted] = []
        for i, line in enumerate(lines):
            m = _PAIR.match(line.rstrip("\r\n"))
            if not m:
                continue
            lhs, rhs = m.group(1), m.group(2)
            # Apple 约定：键与值常相同；源语言文件里 rhs 是待译文本。
            # 取 rhs 作为原文（真正显示给玩家的值），键作上下文。
            src = unescape_body(rhs)
            if not is_translatable(src):
                continue
            col = line.find('"', line.find('=')) + 1   # rhs 开引号之后
            body_start = starts[i] + col
            body_end = body_start + len(rhs)
            key = unescape_body(lhs)
            pid = f"p{i}"
            units.append(Unit(file=rel, path=pid, source=src,
                              context=f"key={key}", max_len=None))
            spans.append(Unitted(pid, src, body_start, body_end, '"', f"key={key}"))
        return units, SpanHandle(text, tf, spans)

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        return apply_spans(doc, tr, out)
