"""Ren'Py 翻译文件适配器（`game/tl/<lang>/*.rpy`）。

Ren'Py 的译文是"块 + 原文注释"的结构：

    # game/ep2d1.rpy:33
    translate chinese ep2d1_aef4bb1b:

        # "The inside of the Zvezdochka cafe is warm."
        "星光咖啡馆里面很暖和。"

    # renpy/common/00accessibility.rpy:28
    old "Self-voicing disabled."
    new "自动语音已禁用。"

所以原文和现成译文都在同一个文件里：注释（或 `old`）是原文，下面那行（或 `new`）
是译文。这正是做"重新翻译并对比"最理想的输入——不需要原版游戏文件。

回写只替换引号内的内容，保留说话人前缀（`m`、`extend`）、缩进和引号本身。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..encoding import read_text as read_text_detected
from ..encoding import write_text as write_text_detected
from ..guard import is_translatable
from ..units import Unit
from .base import Adapter

_BLOCK = re.compile(r"^translate\s+([A-Za-z_]\w*)\s+(\S+):\s*$", re.M)
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')
_OLD = re.compile(r'^\s*old\s+"((?:[^"\\]|\\.)*)"', re.M)
_NEW = re.compile(r'^\s*new\s+"((?:[^"\\]|\\.)*)"', re.M)


def _unescape(s: str) -> str:
    return s.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")


def _escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _speaker(line: str) -> str:
    """取译文行里引号前的前缀（说话人/`extend`），用作上下文。"""
    i = line.find('"')
    return line[:i].strip() if i > 0 else ""


class RenpyTlAdapter(Adapter):
    name = "renpy_tl"
    extensions = (".rpy",)

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        tf = read_text_detected(path)
        text = tf.text
        heads = list(_BLOCK.finditer(text))
        units: list[Unit] = []
        spots: list[dict] = []
        for k, m in enumerate(heads):
            block_id = m.group(2)          # group(1) 是语言列，当前不按语言分支
            end = heads[k + 1].start() if k + 1 < len(heads) else len(text)
            body = text[m.end():end]
            base = m.end()
            if block_id == "strings":     # 正则里冒号在分组外，这里不带冒号
                # old/new 成对：UI 与引擎内置字符串
                pairs = []
                for om in _OLD.finditer(body):
                    nm = _NEW.search(body, om.end())
                    if nm:
                        pairs.append((om, nm))
                for n, (om, nm) in enumerate(pairs):
                    src = _unescape(om.group(1)).strip()
                    if not is_translatable(src):
                        continue
                    s, e = base + nm.start(1), base + nm.end(1)
                    pid = f"{block_id}#{n}"
                    units.append(Unit(file=rel, path=pid, source=src,
                                      context=f"Ren'Py strings {rel}"))
                    spots.append({"path": pid, "start": s, "end": e,
                                  "src": src, "ref": text[s:e]})
                continue
            # 对话块：第一处注释里的引号是原文，其后第一条非注释行是译文
            src = None
            for line in body.splitlines():
                st = line.strip()
                if st.startswith("#"):
                    q = _QUOTED.search(st)
                    if q and src is None:
                        src = _unescape(q.group(1))
                    continue
                if not st:
                    continue
                q = _QUOTED.search(line)
                if q and src is None:
                    src = _unescape(q.group(1))
                if not q:
                    break
                raw_end = base + body.find(line) + q.start(1)
                s, e = raw_end, raw_end + len(q.group(1))
                src = (src or "").strip()
                if src and is_translatable(src):
                    units.append(Unit(file=rel, path=block_id, source=src,
                                      context=f"Ren'Py 对话 {rel}",
                                      max_len=None))
                    spots.append({"path": block_id, "start": s, "end": e,
                                  "src": src, "ref": text[s:e]})
                break
        return units, {"text": text, "spots": spots, "rel": rel, "tf": tf}

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        text = doc["text"]
        spans: list[tuple[int, int, str]] = []
        for spot in doc["spots"]:
            dst = tr.get(spot["path"])
            if not dst:
                continue
            spans.append((spot["start"], spot["end"], _escape(dst)))
        n = 0
        for start, end, val in sorted(spans, reverse=True):
            text = text[:start] + val + text[end:]
            n += 1
        out.parent.mkdir(parents=True, exist_ok=True)
        tf = doc.get("tf")
        if tf is not None:
            write_text_detected(out, tf, text)
        else:
            out.write_text(text, encoding="utf-8", newline="")
        return n
