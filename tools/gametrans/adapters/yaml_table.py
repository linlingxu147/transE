"""YAML 语言表适配器（.yaml / .yml）。

项目未引入 PyYAML，且游戏 YAML 语言表结构很简单（键: 字符串值），
所以只处理标量字符串行，不碰嵌套结构、列表块、锚点、多行块：

    menu:
      start: "Start Game"      # 主菜单
      quit: Quit Game
      gold: "Gold: {0}"

策略：
- 匹配 `缩进 key: 值`，值可以是双引号/单引号/裸串；
- 跳过布尔/数字/null、URL、纯标识符、模板变量行；
- 值后的行内注释 (# ...) 保留不动，只替换值本身；
- 用字符区间精确回写，缩进/换行/编码原样保留。

刻意不处理的（保持原文，交人工）：块标量 `|`/`>`、带 `{{}}` 的模板整行、
含 `: ` 且无引号的复杂值。宁可漏，不可改坏结构——这是文件模式的铁律。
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

# ^(\s*key:\s*)(值)(\s*(?:#.*)?)$
_KV = re.compile(
    r'^(\s*[\w.\-]+\s*:\s*)(?:"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'|([^#\n]*?))(\s*(?:#.*)?)$')


class YamlAdapter(Adapter):
    name = "yaml"
    extensions = (".yaml", ".yml")
    sniffable = True

    def sniff(self, path: Path) -> int:
        try:
            text = path.read_bytes()[:16384].decode("utf-8", "replace")
        except OSError:
            return 0
        kvs = sum(1 for ln in text.splitlines()
                  if re.match(r'^\s*[\w.\-]+\s*:\s*\S', ln) and not ln.lstrip().startswith("#"))
        return min(100, kvs * 20)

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
            body_line = line.rstrip("\r\n")
            if body_line.lstrip().startswith("#"):
                continue
            m = _KV.match(body_line)
            if not m:
                continue
            prefix = m.group(1)
            if m.group(2) is not None:
                raw, quote = m.group(2), '"'
            elif m.group(3) is not None:
                raw, quote = m.group(3), "'"
            else:
                raw, quote = m.group(4).strip(), ""
            if not raw or raw in ("|", ">", "|-", ">-"):
                continue
            src = unescape_body(raw) if quote else raw
            if not is_translatable(src):
                continue
            key = prefix.split(":", 1)[0].strip()
            start = starts[i] + len(prefix) + (1 if quote else 0)
            end = start + len(raw)
            pid = f"L{i}"
            units.append(Unit(file=rel, path=pid, source=src,
                              context=f"key={key}", max_len=None))
            spans.append(Unitted(pid, src, start, end, quote, f"key={key}"))
        return units, SpanHandle(text, tf, spans)

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        return apply_spans(doc, tr, out)
