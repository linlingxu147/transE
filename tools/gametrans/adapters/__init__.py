"""适配器登记表。新格式在这里加一行即可接入。

注意含共享扩展名的适配器顺序：PlainAdapter 在 AppleStringsAdapter 之前，
保证 `pick()` 在无嗅探命中时仍按注册顺序返回老适配器（行为兼容）。
"""
from __future__ import annotations

from pathlib import Path

from .apple_strings import AppleStringsAdapter
from .base import Adapter
from .csv_table import CsvAdapter
from .ini_table import IniAdapter
from .json_dict import JsonAdapter
from .locres import LocresAdapter
from .lua_table import LuaAdapter
from .marshal_rb import MarshalAdapter
from .plain_text import PlainAdapter
from .po_table import PoAdapter
from .renpy_tl import RenpyTlAdapter
from .texture import TextureAdapter
from .xml_table import XmlAdapter
from .yaml_table import YamlAdapter

REGISTRY: list[Adapter] = [
    JsonAdapter(), CsvAdapter(), PlainAdapter(),
    MarshalAdapter(), LocresAdapter(), TextureAdapter(), RenpyTlAdapter(),
    # 新增文本/配置/脚本格式
    PoAdapter(), XmlAdapter(), YamlAdapter(), IniAdapter(), LuaAdapter(),
    AppleStringsAdapter(),
]


def pick(path: Path) -> Adapter | None:
    """按扩展名选适配器；同扩展名多候选时用内容嗅探消歧。

    兼容性：只有一个候选时直接返回，和改造前逐项匹配的结果完全一致；
    只有出现多个候选（目前仅 .strings）才读内容 sniff，失败仍回退到首个候选。
    """
    cands = [a for a in REGISTRY if a.match(path)]
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    # 多候选：sniffable 的按置信度排序，非 sniffable 视为 0；
    # 分数相同保持注册顺序（Python sort 稳定），保证确定性。
    scored = []
    for i, a in enumerate(cands):
        score = 0
        if a.sniffable:
            try:
                score = a.sniff(path)
            except Exception:
                score = 0
        scored.append((-score, i, a))
    scored.sort()
    return scored[0][2]


__all__ = ["Adapter", "CsvAdapter", "JsonAdapter", "PlainAdapter",
           "MarshalAdapter", "LocresAdapter", "TextureAdapter", "RenpyTlAdapter",
           "PoAdapter", "XmlAdapter", "YamlAdapter", "IniAdapter", "LuaAdapter",
           "AppleStringsAdapter", "REGISTRY", "pick"]
