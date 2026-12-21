"""XML 语言资源适配器（.xml / .resx）。

常见形态：
  Android:   <string name="app_name">Ashen Vale</string>
  .NET resx: <data name="Start"><value>Start Game</value></data>
  通用:      <text id="greet">Hello, traveler.</text>

设计克制：不引入 XML 解析器（避免实体/命名空间/格式重排破坏文件），
用正则定位「开始标签 > 文本 < 结束标签」的文本节点，只替换中间文字。
- 跳过含子元素的节点（<b> 这类内联标记交给 markup 层，避免嵌套错乱）；
- 跳过纯空白、CDATA、注释；
- 保留原标签、属性、缩进与编码。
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

# 文本内容节点：<tag ...>text</tag>，text 内不含 < >
_NODE = re.compile(
    r"<([A-Za-z_][\w:.-]*)([^<>]*)>([^<>]*)</\1\s*>", re.S)
# 取属性里的 name/id/key 作上下文
_ATTR_KEY = re.compile(r'\b(?:name|id|key)\s*=\s*"([^"]*)"')

# 只翻这些标签的文本；其余（如 <resources> 容器）忽略
_TEXT_TAGS = {"string", "value", "text", "label", "message", "entry", "item",
              "str", "localized", "Translation", "String"}
_SKIP_TAGS = {"style", "string-array", "plurals", "resources", "root", "data"}


class XmlAdapter(Adapter):
    name = "xml"
    extensions = (".xml", ".resx")
    sniffable = True

    def sniff(self, path: Path) -> int:
        try:
            text = path.read_bytes()[:16384].decode("utf-8", "replace")
        except OSError:
            return 0
        if "<resources" in text or "<root" in text or "<data name=" in text:
            return 60
        return 30 if re.search(r"<string\b|<value\b", text) else 0

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        text = tf.text
        units: list[Unit] = []
        spans: list[Unitted] = []
        for m in _NODE.finditer(text):
            tag, attrs, body = m.group(1), m.group(2), m.group(3)
            if tag not in _TEXT_TAGS or tag in _SKIP_TAGS:
                continue
            if not body.strip() or "<" in body:
                continue
            src = body.strip()
            if not is_translatable(src):
                continue
            key_m = _ATTR_KEY.search(attrs)
            ctx = key_m.group(1) if key_m else tag
            # 区间指向 body 内部；保留前导/尾随空白（若有）
            lead = len(body) - len(body.lstrip())
            start = m.start(3) + lead
            end = m.start(3) + lead + len(src)
            pid = f"n{m.start(3)}"
            units.append(Unit(file=rel, path=pid, source=src,
                              context=ctx, max_len=None))
            spans.append(Unitted(pid, src, start, end, "", ctx))
        return units, SpanHandle(text, tf, spans)

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        return apply_spans(doc, tr, out)
