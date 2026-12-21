"""INI / CFG 配置文件适配器（.ini / .cfg / .conf）。

老游戏常把 UI 文本塞在 INI 里：
    [Menu]
    Start=Start Game
    Quit = Quit Game
    ; 注释
    Gold=Gold: {0}

策略：
- 只处理 `key = value` 或 `key: value` 行；section 名作上下文；
- 跳过 ; / # 注释行、[section] 行、纯数字/布尔/路径值；
- 只替换 value（去首尾空白后），分隔符与空白结构保留；
- 用字符区间精确回写，编码/BOM/换行原样保留。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..encoding import read_text as read_text_detected
from ..guard import is_translatable
from ..units import Unit
from ._span import SpanHandle, Unitted, apply_spans
from .base import Adapter

_SECTION = re.compile(r'^\s*\[([^\]]+)\]\s*$')
# ^(\s*key\s*[=:]\s*)(value)(\s*(?:[;#].*)?)$
_KV = re.compile(r'^(\s*[^=:\[\]#;\n]+?\s*[=:]\s*)(.*?)(\s*(?:[;#].*)?)$')


class IniAdapter(Adapter):
    name = "ini"
    extensions = (".ini", ".cfg", ".conf")
    sniffable = True

    def sniff(self, path: Path) -> int:
        try:
            text = path.read_bytes()[:16384].decode("utf-8", "replace")
        except OSError:
            return 0
        secs = sum(1 for ln in text.splitlines() if _SECTION.match(ln))
        kvs = sum(1 for ln in text.splitlines()
                  if _KV.match(ln) and not ln.lstrip().startswith((";", "#")))
        return min(100, (secs * 20 + kvs * 10))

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
        section = ""
        for i, line in enumerate(lines):
            body = line.rstrip("\r\n")
            st = _SECTION.match(body)
            if st:
                section = st.group(1).strip()
                continue
            if not body.strip() or body.lstrip().startswith((";", "#")):
                continue
            m = _KV.match(body)
            if not m:
                continue
            prefix, value = m.group(1), m.group(2)
            key = prefix.split("=")[0].split(":")[0].strip()
            src = value.strip()
            if not is_translatable(src):
                continue
            lead = len(value) - len(value.lstrip())
            start = starts[i] + len(prefix) + lead
            end = start + len(src)
            pid = f"L{i}"
            ctx = f"[{section}] {key}" if section else key
            units.append(Unit(file=rel, path=pid, source=src,
                              context=ctx, max_len=None))
            spans.append(Unitted(pid, src, start, end, "", ctx))
        return units, SpanHandle(text, tf, spans)

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        return apply_spans(doc, tr, out)
