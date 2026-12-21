"""gettext PO/POT 适配器（.po / .pot）。

PO 是开源游戏、Ren'Py 周边工具、Godot 导出流程里极常见的交换格式：
    msgctxt "menu"
    msgid "Start Game"
    msgstr ""

多行用相邻字符串字面量拼接：
    msgid ""
    "The gate is sealed. "
    "Only the elder may open it."
    msgstr ""

本适配器：
- 提取 msgid（或 msgctxt+msgid）作为原文，msgstr 作为回写区间；
- 跳过 header 条目（msgid 为空）与模糊条目（#, fuzzy）；
- 复数形式 msgid_plural / msgstr[n] 逐 n 处理；
- 只替换 msgstr 的引号内容，注释/标志/换行结构一律不动。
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

_BODY = r'((?:[^"\\]|\\.)*)'
_MSGID = re.compile(r'^\s*msgid\s+"' + _BODY + r'"\s*$')
_MSGID_PLURAL = re.compile(r'^\s*msgid_plural\s+"' + _BODY + r'"\s*$')
_MSGSTR = re.compile(r'^\s*msgstr\s+"' + _BODY + r'"\s*$')
_MSGSTR_N = re.compile(r'^\s*msgstr\[(\d+)\]\s+"' + _BODY + r'"\s*$')
_MSGCTXT = re.compile(r'^\s*msgctxt\s+"' + _BODY + r'"\s*$')
_CONT = re.compile(r'^\s*"' + _BODY + r'"\s*$')
_FLAG = re.compile(r'^\s*#,\s*(.*)$')


class PoAdapter(Adapter):
    name = "po"
    extensions = (".po", ".pot")
    sniffable = True

    def sniff(self, path: Path) -> int:
        try:
            text = path.read_bytes()[:8192].decode("utf-8", "replace")
        except OSError:
            return 0
        score = sum(bool(_MSGID.match(ln)) for ln in text.splitlines())
        return min(100, score * 25)

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        text = tf.text
        lines = text.splitlines(keepends=True)
        # 每行在整份文本里的起始字符偏移，供区间回写精确定位
        starts: list[int] = []
        pos = 0
        for ln in lines:
            starts.append(pos)
            pos += len(ln)
        units: list[Unit] = []
        spans: list[Unitted] = []
        i = 0
        entry_no = 0
        nlines = len(lines)
        while i < nlines:
            # 收集条目头部的注释/标志块，判 fuzzy 与 msgctxt/msgid_plural
            j = i
            fuzzy = False
            ctxt = ""
            while j < nlines and lines[j].lstrip().startswith("#"):
                fm = _FLAG.match(lines[j])
                if fm and "fuzzy" in fm.group(1):
                    fuzzy = True
                j += 1
            if j >= nlines:
                break
            m = _MSGID.match(lines[j])
            if m is None:
                i += 1
                continue
            # msgctxt 通常在注释块之后、msgid 之前（同属 msgid 行 j 之前）
            for h in range(i, j):
                cm = _MSGCTXT.match(lines[h])
                if cm:
                    ctxt = unescape_body(cm.group(1))
            id_parts = [m.group(1)]
            k = j + 1
            while k < nlines and _CONT.match(lines[k]):
                id_parts.append(_CONT.match(lines[k]).group(1))
                k += 1
            msgid = unescape_body("".join(id_parts))
            # msgid_plural 在 msgid 之后、msgstr 之前
            plural_parts = []
            if k < nlines:
                pm = _MSGID_PLURAL.match(lines[k])
                if pm:
                    plural_parts.append(pm.group(1))
                    pk = k + 1
                    while pk < nlines and _CONT.match(lines[pk]):
                        plural_parts.append(_CONT.match(lines[pk]).group(1))
                        pk += 1
                    k = pk
            # 定位 msgstr / msgstr[n]，但不越过下一条 msgid
            s = k
            while s < nlines and not (_MSGSTR.match(lines[s]) or _MSGSTR_N.match(lines[s])):
                if _MSGID.match(lines[s]) or s > k + 60:
                    break
                s += 1
            if s >= nlines or not (_MSGSTR.match(lines[s]) or _MSGSTR_N.match(lines[s])):
                i = k
                continue
            if not msgid or fuzzy:      # header / 模糊条目跳过
                i = s + 1
                continue
            # 收集 msgstr 目标：n -> (行号, 引号内正文, 正文在行内的列偏移)
            targets: list[tuple[int, int, str, int]] = []
            sm0 = _MSGSTR.match(lines[s])
            if sm0:
                q = lines[s].find('"')
                targets.append((0, s, sm0.group(1), q + 1))
            else:
                t = s
                while t < nlines:
                    nm = _MSGSTR_N.match(lines[t])
                    if not nm:
                        break
                    q = lines[t].find('"', lines[t].find(']'))
                    targets.append((int(nm.group(1)), t, nm.group(2), q + 1))
                    t += 1
            sources = [msgid]
            if plural_parts:
                sources.append(unescape_body("".join(plural_parts)))
            for idx, ln_no, body, col in targets:
                src = sources[0] if idx == 0 or idx >= len(sources) else sources[idx]
                if not is_translatable(src):
                    continue
                body_start = starts[ln_no] + col
                body_end = body_start + len(body)
                pid = f"e{entry_no}" + (f".p{idx}" if plural_parts else "")
                ctx = ctxt or f"po#{entry_no}"
                units.append(Unit(file=rel, path=pid, source=src,
                                  context=ctx, max_len=None))
                spans.append(Unitted(pid, src, body_start, body_end, '"', ctx))
            i = s + 1
            entry_no += 1
        return units, SpanHandle(text, tf, spans)

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        return apply_spans(doc, tr, out)
