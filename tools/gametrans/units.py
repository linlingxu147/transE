"""翻译单元模型：把任意游戏文件抽成统一的 (uid, source, context, max_len)。

设计约束：
1. 单元必须能唯一定位回原文件（file + path），否则回写就是猜。
2. 单元必须自带上下文，供术语与人工复核判断同文不同义。
3. 单元不允许携带已翻译内容，翻译结果单独落盘，便于中断续跑与逐条替换。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Unit:
    file: str                       # 相对游戏根目录的路径，用作回写目标
    path: str                       # 文件内定位表达式，如 items[3].name
    source: str                     # 原文，绝不为空
    context: str = ""               # 上下文提示：同文件相邻 key / 说话人 / 表头
    max_len: int | None = None      # 目标长度上限（ANSI 字符数），None 表示不限
    tags: list[str] = field(default_factory=list)   # 标记：ui / dialogue / item ...

    @property
    def uid(self) -> str:
        raw = f"{self.file}|{self.path}".encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:16]

    def to_json(self) -> str:
        d = asdict(self)
        d["uid"] = self.uid
        return json.dumps(d, ensure_ascii=False)


def load_units(path: str | Path) -> list[Unit]:
    out: list[Unit] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            d.pop("uid", None)
            out.append(Unit(**d))
    return out


def save_units(units: list[Unit], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for u in units:
            f.write(u.to_json() + "\n")


# ---------------------------------------------------------------- 路径表达式

class Sym:
    """Ruby 符号键。与字符串区分开，避免 {:name => "name"} 这类哈希撞键。"""
    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other):
        return isinstance(other, Sym) and other.name == self.name

    def __hash__(self):
        return hash(("sym", self.name))

    def __repr__(self):
        return f":{self.name}"


def _split_path(expr: str) -> list:
    """把 a.b[2].c 拆成 ['a', 'b', 2, 'c']；{name} 段拆成 Sym(name)。

    符号段用于 Ruby Marshal 这类以符号为键的结构。不支持转义，够用且好读。
    """
    parts: list = []
    buf = ""
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch == ".":
            if buf:
                parts.append(buf)
                buf = ""
        elif ch == "[":
            if buf:
                parts.append(buf)
                buf = ""
            j = expr.index("]", i)
            parts.append(int(expr[i + 1:j]))
            i = j
        elif ch == "{":
            if buf:
                parts.append(buf)
                buf = ""
            j = expr.index("}", i)
            parts.append(Sym(expr[i + 1:j]))
            i = j
        else:
            buf += ch
        i += 1
    if buf:
        parts.append(buf)
    return parts


def get_by_path(doc, expr: str):
    cur = doc
    for p in _split_path(expr):
        cur = cur[p]
    return cur


def set_by_path(doc, expr: str, value) -> None:
    parts = _split_path(expr)
    cur = doc
    for p in parts[:-1]:
        cur = cur[p]
    cur[parts[-1]] = value