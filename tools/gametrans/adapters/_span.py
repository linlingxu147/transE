"""新格式适配器共用的「字符区间回写」骨架。

很多配置/语言文件（PO、YAML、INI、Lua、.strings）的结构是：
原文字符串嵌在一堆语法噪声里，翻译时只该替换引号之间的那段文字，
其余字符一个都不能动。逐行重建（像 PlainAdapter）会把注释、格式、缩进
全部重排，对这类文件是灾难。

本模块提供：
- SpanHandle：记录整份文本 + 一批 (path, start, end, kind) 区间；
- apply_spans：按译文替换区间并整体回写，支持引号包裹与转义保留；
- quote/unquote：常见引号与转义的进出。

kind 决定回写时如何处理：
- "raw"   译文直接写入区间（PO 的 msgstr 内容、YAML 裸值）
- "quoted"区间本身不含引号，按原文引号风格重新包裹并转义
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..encoding import write_text as write_text_detected


@dataclass
class Unitted:
    path: str
    source: str
    start: int                  # 原文区间起点（指向引号内的内容起点）
    end: int                    # 区间终点
    quote: str = ""             # 包裹引号（" / '），空表示裸值
    context: str = ""
    max_len: int | None = None


@dataclass
class SpanHandle:
    text: str
    tf: Any                     # encoding.TextFile，用于原编码回写
    spans: list[Unitted] = field(default_factory=list)

    def by_path(self) -> dict[str, Unitted]:
        return {s.path: s for s in self.spans}


def escape_body(value: str, quote: str) -> str:
    """把译文按引号风格转义。只处理该引号所需的最小转义集。"""
    if not quote:
        return value
    out = value.replace("\\", "\\\\")
    if quote == '"':
        out = out.replace('"', '\\"')
    elif quote == "'":
        out = out.replace("'", "\\'")
    return out


def unescape_body(raw: str) -> str:
    """把引号内的转义序列还原成可翻译文本。"""
    out: list[str] = []
    i = 0
    simple = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'", "\\": "\\"}
    while i < len(raw):
        if raw[i] == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            # 未知转义（如 \uXXXX）原样保留，交给占位符守门层比对
        out.append(raw[i])
        i += 1
    return "".join(out)


def apply_spans(handle: SpanHandle, tr: dict[str, str], out: Path) -> int:
    """按 path 替换区间并回写，返回写入条数。

    从后往前替换，避免前面的替换改变后面区间的字符偏移。
    缺失的译文保留原文；原编码/BOM/换行风格由 tf 保留。
    """
    text = handle.text
    edits: list[tuple[int, int, str]] = []
    n = 0
    for s in handle.spans:
        dst = tr.get(s.path)
        if not dst:
            continue
        body = escape_body(dst, s.quote)
        edits.append((s.start, s.end, body))
        n += 1
    for start, end, body in sorted(edits, key=lambda e: -e[0]):
        text = text[:start] + body + text[end:]
    out.parent.mkdir(parents=True, exist_ok=True)
    write_text_detected(out, handle.tf, text)
    return n
