"""覆盖：Unreal Engine .locres（编译后的本地化资源）。

布局依据 CUE4Parse 的 FTextLocalizationResource 读取实现核对：
  magic(16B FGuid) + version(1B)
  v>=1: int64 字符串表偏移（-1 表示空表）
  v>=2: uint32 条目总数
  uint32 命名空间数
    每个命名空间: [v>=2: uint32 哈希] + FString 名 + uint32 键数
      每个键: [v>=2: uint32 哈希] + FString 键 + uint32 源串哈希
              + (v>=1: int32 字符串表索引 | v0: FString 内联译文)
  字符串表: int32 数量 + 每项 FString + [v>=2: int32 引用计数]

版本：0=Legacy(无 magic) 1=Compact 2=Optimized_CRC32 3=Optimized_CityHash64_UTF16。
只改译文，命名空间/键/源串哈希原样保留，不重算 CRC，避免哈希口径差异。
安全网：写完重新解析逐条比对，不一致拒绝落盘。
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from ..guard import is_translatable
from ..units import Unit
from .base import Adapter

MAGIC = bytes.fromhex("0E147475674A03FC4A15909DC3377F1B")
LATEST = 3


class LocresError(Exception):
    pass


class FString:
    __slots__ = ("raw", "utf16")

    def __init__(self, raw: bytes, utf16: bool):
        self.raw = raw
        self.utf16 = utf16

    @property
    def text(self) -> str:
        if self.utf16:
            return self.raw.decode("utf-16-le", "replace")
        return self.raw.decode("utf-8", "replace")

    @classmethod
    def from_text(cls, s: str) -> "FString":
        if s.isascii():
            return cls(s.encode("ascii"), False)
        return cls(s.encode("utf-16-le"), True)


def _read_fstring(buf: bytes, pos: int) -> tuple[FString, int]:
    if pos + 4 > len(buf):
        raise LocresError("FString 长度越界")
    n = struct.unpack_from("<i", buf, pos)[0]
    pos += 4
    if n == 0:
        return FString(b"", False), pos
    if n > 0:
        if pos + n > len(buf):
            raise LocresError("FString ANSI 越界")
        return FString(buf[pos:pos + n - 1], False), pos + n
    cnt = -n
    if pos + cnt * 2 > len(buf):
        raise LocresError("FString UTF16 越界")
    return FString(buf[pos:pos + (cnt - 1) * 2], True), pos + cnt * 2


def _write_fstring(fs: FString) -> bytes:
    if not fs.raw:
        return struct.pack("<i", 0)
    if fs.utf16:
        body = fs.raw + b"\x00\x00"
        return struct.pack("<i", -(len(body) // 2)) + body
    body = fs.raw + b"\x00"
    return struct.pack("<i", len(body)) + body


def parse(data: bytes) -> dict:
    pos = 0
    has_magic = data[:16] == MAGIC
    if has_magic:
        version = data[16]
        pos = 17
    else:
        version = 0
    if version > LATEST:
        raise LocresError(f"locres 版本 {version} 过新，不支持")

    lut: list[FString] = []
    refcounts: list[int] = []
    if version >= 1:
        offset = struct.unpack_from("<q", data, pos)[0]
        pos += 8
        if offset != -1:
            save = pos
            pos = offset
            count = struct.unpack_from("<i", data, pos)[0]
            pos += 4
            for _ in range(count):
                fs, pos = _read_fstring(data, pos)
                lut.append(fs)
                if version >= 2:
                    refcounts.append(struct.unpack_from("<i", data, pos)[0])
                    pos += 4
                else:
                    refcounts.append(-1)
            pos = save

    entries_count = 0
    if version >= 2:
        entries_count = struct.unpack_from("<I", data, pos)[0]
        pos += 4

    ns_count = struct.unpack_from("<I", data, pos)[0]
    pos += 4
    namespaces = []
    for _ in range(ns_count):
        ns_hash = None
        if version >= 2:
            ns_hash = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        name, pos = _read_fstring(data, pos)
        key_count = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        keys = []
        for _ in range(key_count):
            k_hash = None
            if version >= 2:
                k_hash = struct.unpack_from("<I", data, pos)[0]
                pos += 4
            key, pos = _read_fstring(data, pos)
            src_hash = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            if version >= 1:
                index = struct.unpack_from("<i", data, pos)[0]
                pos += 4
                text = lut[index].text if 0 <= index < len(lut) else ""
                inline = None
            else:
                inline, pos = _read_fstring(data, pos)
                index = -1
                text = inline.text
            keys.append({"key": key, "hash": k_hash, "src_hash": src_hash,
                         "index": index, "text": text, "inline": inline})
        namespaces.append({"name": name, "hash": ns_hash, "keys": keys})

    return {"version": version, "has_magic": has_magic, "namespaces": namespaces,
            "lut": lut, "refcounts": refcounts, "entries_count": entries_count,
            "_raw": data}


def serialize(doc: dict) -> bytes:
    v = doc["version"]
    out = bytearray()
    if doc["has_magic"]:
        out += MAGIC
        out.append(v)
    offset_pos = None
    if v >= 1:
        offset_pos = len(out)
        out += struct.pack("<q", -1)
    total = sum(len(ns["keys"]) for ns in doc["namespaces"])
    if v >= 2:
        out += struct.pack("<I", total)
    out += struct.pack("<I", len(doc["namespaces"]))

    # 重建字符串表：按首次出现顺序，未改动的串保留原始字节与编码
    lut: list[FString] = []
    lut_index: dict[str, int] = {}
    refcounts: list[int] = []
    for ns in doc["namespaces"]:
        for e in ns["keys"]:
            orig = e.get("inline")
            if v >= 1 and 0 <= e["index"] < len(doc["lut"]):
                orig = doc["lut"][e["index"]]
            if orig is not None and e["text"] == orig.text:
                fs = orig
            else:
                fs = FString.from_text(e["text"])
            idx = lut_index.get(fs.text)
            if idx is None:
                idx = len(lut)
                lut_index[fs.text] = idx
                lut.append(fs)
                refcounts.append(0)
            refcounts[idx] += 1
            e["_new_index"] = idx

    for ns in doc["namespaces"]:
        if v >= 2:
            out += struct.pack("<I", ns["hash"] or 0)
        out += _write_fstring(ns["name"])
        out += struct.pack("<I", len(ns["keys"]))
        for e in ns["keys"]:
            if v >= 2:
                out += struct.pack("<I", e["hash"] or 0)
            out += _write_fstring(e["key"])
            out += struct.pack("<I", e["src_hash"])
            if v >= 1:
                out += struct.pack("<i", e["_new_index"])
            else:
                orig = e.get("inline")
                fs = orig if (orig is not None and e["text"] == orig.text) \
                    else FString.from_text(e["text"])
                out += _write_fstring(fs)

    if v >= 1:
        struct.pack_into("<q", out, offset_pos, len(out))
        out += struct.pack("<i", len(lut))
        for fs, rc in zip(lut, refcounts):
            out += _write_fstring(fs)
            if v >= 2:
                out += struct.pack("<i", rc)
    return bytes(out)


def _verify(doc: dict, data: bytes) -> None:
    back = parse(data)
    if back["version"] != doc["version"]:
        raise LocresError("自检失败：版本不一致")
    a, b = doc["namespaces"], back["namespaces"]
    if len(a) != len(b):
        raise LocresError("自检失败：命名空间数不一致")
    for na, nb in zip(a, b):
        if na["name"].text != nb["name"].text or na["hash"] != nb["hash"]:
            raise LocresError("自检失败：命名空间不一致")
        if len(na["keys"]) != len(nb["keys"]):
            raise LocresError("自检失败：键数不一致")
        for ea, eb in zip(na["keys"], nb["keys"]):
            if (ea["key"].text != eb["key"].text or ea["hash"] != eb["hash"]
                    or ea["src_hash"] != eb["src_hash"] or ea["text"] != eb["text"]):
                raise LocresError("自检失败：条目不一致")


class LocresAdapter(Adapter):
    name = "locres"
    extensions = (".locres",)

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        doc = parse(path.read_bytes())
        units: list[Unit] = []
        for i, ns in enumerate(doc["namespaces"]):
            for j, e in enumerate(ns["keys"]):
                if is_translatable(e["text"]):
                    units.append(Unit(
                        file=rel, path=f"namespaces[{i}].keys[{j}].text",
                        source=e["text"],
                        context=f"{ns['name'].text}/{e['key'].text}", max_len=None))
        return units, doc

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        from ..units import set_by_path
        n = 0
        for expr, value in tr.items():
            try:
                set_by_path(doc, expr, value)
                n += 1
            except (KeyError, IndexError, TypeError):
                continue
        if n == 0:
            data = doc["_raw"]                 # 无改动原样落盘，保证字节恒等
        else:
            data = serialize(doc)
            _verify(doc, data)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return n