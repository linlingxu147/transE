"""Lua 表字符串适配器（.lua）。

Love2D / 独立游戏常把文案放在 Lua 表里：
    local L = {
        start = "Start Game",
        gold = "Gold: {0}",
        ["quit"] = "Quit Game",
        greet = 'Hello, traveler.',
    }

本适配器只抓「赋值右侧的引号字符串」，把左边的键作上下文。
刻意不碰：函数调用参数、纯逻辑字符串、require 路径——这些改了会破坏脚本。
判别靠行形态：`key = "..."` 或 `["key"] = "..."` 或 `[n] = "..."`。

回写只替换引号内正文，转义按引号风格保留，缩进/逗号/注释不动。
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

# (前置: 键 = ) ("..." 或 '...') (后置: , 或 ; 或行尾)
_DQ = re.compile(r'^(\s*(?:\[[^\]]+\]|[A-Za-z_]\w*)\s*=\s*)"((?:[^"\\]|\\.)*)"(.*)$')
_SQ = re.compile(r"^(\s*(?:\[[^\]]+\]|[A-Za-z_]\w*)\s*=\s*)'((?:[^'\\]|\\.)*)'(.*)$")


class LuaAdapter(Adapter):
    name = "lua"
    extensions = (".lua",)
    sniffable = True

    def sniff(self, path: Path) -> int:
        try:
            text = path.read_bytes()[:16384].decode("utf-8", "replace")
        except OSError:
            return 0
        hits = sum(1 for ln in text.splitlines()
                   if _DQ.match(ln) or _SQ.match(ln))
        return min(100, hits * 25)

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
            body = line.rstrip("\r\n")
            if body.lstrip().startswith("--"):
                continue
            m = _DQ.match(body)
            quote = '"'
            if not m:
                m = _SQ.match(body)
                quote = "'"
            if not m:
                continue
            prefix, raw = m.group(1), m.group(2)
            src = unescape_body(raw)
            if not is_translatable(src):
                continue
            # 键名（前置里 = 之前的部分）
            key = prefix.rsplit("=", 1)[0].strip().strip("[]\"'")
            # prefix 不含开引号，正文起点要越过它 (+1)
            start = starts[i] + len(prefix) + 1
            end = start + len(raw)
            pid = f"L{i}"
            units.append(Unit(file=rel, path=pid, source=src,
                              context=f"key={key}", max_len=None))
            spans.append(Unitted(pid, src, start, end, quote, f"key={key}"))
        return units, SpanHandle(text, tf, spans)

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        return apply_spans(doc, tr, out)
