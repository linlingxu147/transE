"""适配器登记表。新格式在这里加一行即可接入。"""
from __future__ import annotations

from pathlib import Path

from .base import Adapter
from .csv_table import CsvAdapter
from .json_dict import JsonAdapter
from .locres import LocresAdapter
from .marshal_rb import MarshalAdapter
from .plain_text import PlainAdapter
from .renpy_tl import RenpyTlAdapter
from .texture import TextureAdapter

REGISTRY: list[Adapter] = [
    JsonAdapter(), CsvAdapter(), PlainAdapter(),
    MarshalAdapter(), LocresAdapter(), TextureAdapter(), RenpyTlAdapter(),
]


def pick(path: Path) -> Adapter | None:
    for a in REGISTRY:
        if a.match(path):
            return a
    return None


__all__ = ["Adapter", "CsvAdapter", "JsonAdapter", "PlainAdapter",
           "MarshalAdapter", "LocresAdapter", "TextureAdapter", "RenpyTlAdapter",
           "REGISTRY", "pick"]