"""覆盖：文本型 JSON。

一网打尽 RPG Maker MV/MZ 的 data/*.json、Godot 导出的 csv→json、
以及绝大多数独立游戏的 strings/en.json 语言包。这类格式没有长度字段、
没有二进制偏移，回写不会破坏结构，是预翻译最安全的入口。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..encoding import read_text as read_text_detected
from ..encoding import write_text as write_text_detected
from ..guard import is_translatable
from ..units import Unit, set_by_path
from .base import Adapter

# 这些 key 底下全是配置值，进去逐字翻译只会制造 bug
SKIP_KEYS = re.compile(
    r"(^|_)(id|uuid|guid|key|hash|path|file|url|uri|icon|sprite|texture|tex|"
    r"image|img|audio|bgm|se|sound|voice|clip|prefab|shader|scene|font|color|"
    r"colour|version|ver|sha\d*|md5|script|code|plugin|tag|type|slot|index)(_|$)",
    re.I,
)


class JsonAdapter(Adapter):
    name = "json"
    extensions = (".json",)

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        doc = json.loads(tf.text)
        units: list[Unit] = []
        self._walk(doc, "", rel, units)
        # 编码信息随句柄带到 repack，回写时原样保留（BOM / 字节序 / 编码）
        return units, {"doc": doc, "tf": tf}

    def _walk(self, node: Any, expr: str, rel: str, out: list[Unit]) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str) and k and SKIP_KEYS.search(k):
                    continue
                child = f"{expr}.{k}" if expr else str(k)
                # 表名带进上下文：同一句 "Attack" 在 skills 和 ui 里意思不同
                self._walk(v, child, rel, out)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                self._walk(v, f"{expr}[{i}]", rel, out)
        elif isinstance(node, str) and is_translatable(node):
            out.append(Unit(file=rel, path=expr, source=node,
                            context=_context(expr), max_len=None))

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        # 兼容旧调用：doc 可能是纯结构（旧格式），也可能是带编码信息的句柄
        tf = doc.get("tf") if isinstance(doc, dict) and "doc" in doc else None
        root = doc["doc"] if tf is not None else doc
        n = 0
        for expr, value in tr.items():
            try:
                set_by_path(root, expr, value)
                n += 1
            except (KeyError, IndexError, TypeError):
                continue
        text = json.dumps(root, ensure_ascii=False, indent=2)
        out.parent.mkdir(parents=True, exist_ok=True)
        if tf is not None:
            write_text_detected(out, tf, text)
        else:
            out.write_text(text, encoding="utf-8")
        return n


def _context(expr: str) -> str:
    """取路径里最后两层作为上下文线索，去掉下标噪声。"""
    parts = [p for p in expr.replace("[", ".").replace("]", "").split(".") if p]
    return "/".join(parts[-3:-1])