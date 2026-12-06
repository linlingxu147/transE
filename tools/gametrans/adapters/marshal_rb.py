"""覆盖：Ruby Marshal（RPG Maker XP / VX / VX Ace 的 .rxdata / .rvdata / .rvdata2）。

纯 Python 实现 Marshal 4.8 的一个子集，够读 RPG Maker 数据文件：
nil / bool / fixnum / symbol / string(含 I 实例变量) / array / hash / object(o) /
user class(u，Color/Tone/Font 原样保留) / float / bignum / 对象链接(@)。
遇到子集外的类型直接抛错，绝不猜着写——写坏一个字节游戏就加载失败。

安全网：repack 写完后立刻重新解析并逐字段比对，不一致就拒绝落盘。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..guard import is_translatable
from ..units import Sym, Unit, _split_path
from .base import Adapter


class MarshalError(Exception):
    pass


class Str:
    __slots__ = ("raw", "ivars")

    def __init__(self, raw: bytes, ivars: dict | None = None):
        self.raw = raw
        self.ivars = ivars or {}

    @property
    def text(self) -> str:
        if self.ivars.get(Sym("E")) is True:
            return self.raw.decode("utf-8", "replace")
        try:
            return self.raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return self.raw.decode("cp932")
            except UnicodeDecodeError:
                return self.raw.decode("latin-1")


class RbObject:
    __slots__ = ("cls", "ivars")

    def __init__(self, cls: Sym):
        self.cls = cls
        self.ivars: dict = {}

    def __getitem__(self, k):
        return self.ivars[k]

    def __setitem__(self, k, v):
        self.ivars[k] = v


class UserClass:
    __slots__ = ("cls", "raw")

    def __init__(self, cls: Sym, raw: bytes):
        self.cls = cls
        self.raw = raw


class Float:
    __slots__ = ("raw",)

    def __init__(self, raw: bytes):
        self.raw = raw


class Bignum:
    __slots__ = ("sign", "raw")

    def __init__(self, sign: str, raw: bytes):
        self.sign = sign
        self.raw = raw


# ---------------------------------------------------------------- 读

class Reader:
    def __init__(self, data: bytes):
        self.buf = data
        self.pos = 0
        self.symbols: list[Sym] = []
        self.objects: list = []

    def _read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.buf):
            raise MarshalError(f"越界读取 n={n} pos={self.pos}")
        b = self.buf[self.pos:self.pos + n]
        self.pos += n
        return b

    def _byte(self) -> int:
        return self._read(1)[0]

    def _i8(self) -> int:
        v = self._byte()
        return v - 256 if v >= 128 else v

    def _fixnum(self) -> int:
        c = self._i8()
        if c == 0:
            return 0
        if 6 <= c <= 127:
            return c - 5
        if -128 <= c <= -6:
            return c + 5
        if 1 <= c <= 4:
            return int.from_bytes(self._read(c), "little")
        if -4 <= c <= -1:
            n = -c
            return int.from_bytes(self._read(n), "little") - (1 << (8 * n))
        raise MarshalError(f"非法 fixnum 前导字节 {c}")

    def _bytes(self) -> bytes:
        return self._read(self._fixnum())

    def _symbol(self) -> Sym:
        s = Sym(self._bytes().decode("utf-8", "surrogateescape"))
        self.symbols.append(s)
        return s

    def load(self):
        if self._read(2) != b"\x04\x08":
            raise MarshalError("不是 Marshal 4.8 文件")
        root = self._obj()
        if self.pos != len(self.buf):
            raise MarshalError(f"尾部剩余 {len(self.buf) - self.pos} 字节，结构未完整支持")
        return root

    def _obj(self):
        t = chr(self._byte())
        if t == "0":
            return None
        if t == "T":
            return True
        if t == "F":
            return False
        if t == "i":
            return self._fixnum()
        if t == ":":
            return self._symbol()
        if t == ";":
            return self.symbols[self._fixnum()]
        if t == '"':
            s = Str(self._bytes())
            self.objects.append(s)
            return s
        if t == "I":
            inner = self._obj()
            n = self._fixnum()
            ivars = {}
            for _ in range(n):
                k = self._obj()
                ivars[k] = self._obj()
            if not isinstance(inner, Str):
                raise MarshalError("I 包装了非字符串对象，子集不支持")
            inner.ivars = ivars
            return inner
        if t == "[":
            n = self._fixnum()
            arr: list = []
            self.objects.append(arr)
            for _ in range(n):
                arr.append(self._obj())
            return arr
        if t == "{":
            n = self._fixnum()
            h: dict = {}
            self.objects.append(h)
            for _ in range(n):
                k = self._obj()
                h[k] = self._obj()
            return h
        if t == "@":
            return self.objects[self._fixnum()]
        if t == "o":
            cls = self._obj()
            n = self._fixnum()
            obj = RbObject(cls)
            self.objects.append(obj)
            for _ in range(n):
                k = self._obj()
                obj.ivars[k] = self._obj()
            return obj
        if t == "u":
            cls = self._obj()
            u = UserClass(cls, self._bytes())
            self.objects.append(u)
            return u
        if t == "f":
            f = Float(self._bytes())
            self.objects.append(f)
            return f
        if t == "l":
            sign = chr(self._byte())
            n = self._fixnum()
            b = Bignum(sign, self._read(n * 2))
            self.objects.append(b)
            return b
        raise MarshalError(f"不支持的 Marshal 类型 {t!r} @ {self.pos - 1}")


# ---------------------------------------------------------------- 写

def _w_fixnum(n: int) -> bytes:
    if n == 0:
        return b"\x00"
    if 1 <= n <= 122:
        return bytes([n + 5])
    if -123 <= n <= -1:
        return bytes([(n - 5) & 0xFF])
    if n > 0:
        b = n.to_bytes(8, "little")
        k = 4
        while k > 1 and b[k - 1] == 0:
            k -= 1
        if n >= (1 << (8 * k)):
            raise MarshalError(f"整数过大 {n}")
        return bytes([k]) + b[:k]
    b = (n & ((1 << 64) - 1)).to_bytes(8, "little")
    k = 4
    while k > 1 and b[k - 1] == 0xFF:
        k -= 1
    return bytes([(-k) & 0xFF]) + b[:k]


def _w_bytes(raw: bytes) -> bytes:
    return _w_fixnum(len(raw)) + raw


class Writer:
    def __init__(self):
        self.symbols: dict[str, int] = {}
        self.links: dict[int, int] = {}

    def dump(self, root) -> bytes:
        return b"\x04\x08" + self.w(root)

    def _link(self, obj) -> bytes | None:
        idx = self.links.get(id(obj))
        if idx is not None:
            return b"@" + _w_fixnum(idx)
        self.links[id(obj)] = len(self.links)
        return None

    def _sym(self, s: Sym) -> bytes:
        idx = self.symbols.get(s.name)
        if idx is not None:
            return b";" + _w_fixnum(idx)
        self.symbols[s.name] = len(self.symbols)
        return b":" + _w_bytes(s.name.encode("utf-8", "surrogateescape"))

    def w(self, obj) -> bytes:
        if obj is None:
            return b"0"
        if obj is True:
            return b"T"
        if obj is False:
            return b"F"
        if isinstance(obj, int):
            return b"i" + _w_fixnum(obj)
        if isinstance(obj, Sym):
            return self._sym(obj)
        if isinstance(obj, Str):
            return self._string(obj)
        if isinstance(obj, list):
            return self._array(obj)
        if isinstance(obj, dict):
            return self._hash(obj)
        if isinstance(obj, RbObject):
            return self._object(obj)
        if isinstance(obj, UserClass):
            link = self._link(obj)
            if link:
                return link
            return b"u" + self.w(obj.cls) + _w_bytes(obj.raw)
        if isinstance(obj, Float):
            link = self._link(obj)
            if link:
                return link
            return b"f" + _w_bytes(obj.raw)
        if isinstance(obj, Bignum):
            link = self._link(obj)
            if link:
                return link
            return b"l" + obj.sign.encode() + _w_fixnum(len(obj.raw) // 2) + obj.raw
        raise MarshalError(f"无法序列化 {type(obj).__name__}")

    def _string(self, s: Str) -> bytes:
        link = self._link(s)
        if link:
            return link
        body = b'"' + _w_bytes(s.raw)
        if s.ivars:
            iv = b"".join(self.w(k) + self.w(v) for k, v in s.ivars.items())
            return b"I" + body + _w_fixnum(len(s.ivars)) + iv
        return body

    def _array(self, a: list) -> bytes:
        link = self._link(a)
        if link:
            return link
        return b"[" + _w_fixnum(len(a)) + b"".join(self.w(x) for x in a)

    def _hash(self, h: dict) -> bytes:
        link = self._link(h)
        if link:
            return link
        body = b"".join(self.w(k) + self.w(v) for k, v in h.items())
        return b"{" + _w_fixnum(len(h)) + body

    def _object(self, o: RbObject) -> bytes:
        link = self._link(o)
        if link:
            return link
        cls = self.w(o.cls)                    # 类符号必须先于实例变量入表
        body = b"".join(self.w(k) + self.w(v) for k, v in o.ivars.items())
        return b"o" + cls + _w_fixnum(len(o.ivars)) + body


def loads(data: bytes):
    return Reader(data).load()


def dumps(root) -> bytes:
    return Writer().dump(root)


def _deep_eq(a, b) -> bool:
    if isinstance(a, Str) and isinstance(b, Str):
        return a.raw == b.raw and _deep_eq(a.ivars, b.ivars)
    if isinstance(a, RbObject) and isinstance(b, RbObject):
        return a.cls == b.cls and _deep_eq(a.ivars, b.ivars)
    if isinstance(a, UserClass) and isinstance(b, UserClass):
        return a.cls == b.cls and a.raw == b.raw
    if isinstance(a, Float) and isinstance(b, Float):
        return a.raw == b.raw
    if isinstance(a, Bignum) and isinstance(b, Bignum):
        return a.sign == b.sign and a.raw == b.raw
    if isinstance(a, dict) and isinstance(b, dict):
        if len(a) != len(b):
            return False
        return all(_deep_eq(ka, kb) and _deep_eq(va, vb)
                   for (ka, va), (kb, vb) in zip(a.items(), b.items()))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_deep_eq(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


# ---------------------------------------------------------------- 适配器

# 只有这些事件码的参数是玩家可见文本。355/655 是脚本，白名单天然排除。
_TEXT_CODES = {401, 405, 102}
_SKIP_IVARS = {Sym("@script"), Sym("@note")}
# 资源文件名，不是玩家可见文本；@name / @display_name / @game_title 仍要翻
_RES_NAME_IVARS = {
    Sym("@face_name"), Sym("@character_name"), Sym("@battler_name"),
    Sym("@icon_name"), Sym("@parallax_name"), Sym("@tileset_name"),
}
_SKIP_CLASSES = {
    "RPG::BGM", "RPG::BGS", "RPG::ME", "RPG::SE", "RPG::AudioFile",
    "RPG::MoveRoute", "RPG::MoveCommand",
}
_CODE_MARKERS = ("$game_", "$data_", "def ", "class ", "module ", "SceneManager",
                 "RGSS", "Graphics.")


def _looks_like_code(s: str) -> bool:
    return any(m in s for m in _CODE_MARKERS)


def _join(expr: str, seg: str) -> str:
    if seg.startswith("["):
        return expr + seg
    return f"{expr}.{seg}" if expr else seg


class MarshalAdapter(Adapter):
    name = "marshal"
    extensions = (".rxdata", ".rvdata", ".rvdata2")

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        if path.stem.lower() == "scripts":
            return [], None                      # 脚本库整文件跳过
        doc = loads(path.read_bytes())
        units: list[Unit] = []
        text_codes = _TEXT_CODES | ({101} if path.suffix.lower() == ".rxdata" else set())
        self._walk(doc, "", rel, units, text_codes)
        return units, doc

    def _walk(self, node, expr: str, rel: str, out: list[Unit], codes: set) -> None:
        if isinstance(node, RbObject):
            cname = node.cls.name
            if cname in _SKIP_CLASSES:
                return
            if cname == "RPG::EventCommand":
                self._event_command(node, expr, rel, out, codes)
                return
            for k, v in node.ivars.items():
                if k in _SKIP_IVARS or k in _RES_NAME_IVARS:
                    continue
                self._walk(v, _join(expr, "{" + k.name + "}"), rel, out, codes)
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, Sym):
                    seg = "{" + k.name + "}"
                elif isinstance(k, int):
                    seg = f"[{k}]"
                else:
                    seg = str(k)
                self._walk(v, _join(expr, seg), rel, out, codes)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                self._walk(v, f"{expr}[{i}]", rel, out, codes)
        elif isinstance(node, Str):
            t = node.text
            if is_translatable(t) and not _looks_like_code(t):
                out.append(Unit(file=rel, path=expr, source=t,
                                context=_ctx(expr), max_len=None))

    def _event_command(self, obj: RbObject, expr: str, rel: str,
                       out: list[Unit], codes: set) -> None:
        code = obj.ivars.get(Sym("@code"))
        params = obj.ivars.get(Sym("@parameters"))
        if code not in codes or not isinstance(params, list) or not params:
            return
        base = _join(expr, "{@parameters}")
        if code == 102:                        # 选项：params[0] 是字符串数组
            choices = params[0]
            if isinstance(choices, list):
                for i, c in enumerate(choices):
                    if isinstance(c, Str) and is_translatable(c.text):
                        out.append(Unit(file=rel, path=f"{base}[0][{i}]",
                                        source=c.text, context="choice", max_len=None))
            return
        first = params[0]
        if isinstance(first, Str) and is_translatable(first.text):
            out.append(Unit(file=rel, path=f"{base}[0]", source=first.text,
                            context=f"cmd{code}", max_len=None))

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        if doc is None:
            return 0
        n = 0
        for expr, value in tr.items():
            try:
                cur = doc
                parts = _split_path(expr)
                for p in parts[:-1]:
                    cur = cur[p]
                old = cur[parts[-1]]
                if isinstance(old, Str):
                    iv = dict(old.ivars)
                    iv[Sym("E")] = True        # 中文必须按 UTF-8 标记
                    cur[parts[-1]] = Str(value.encode("utf-8"), iv)
                    n += 1
            except (KeyError, IndexError, TypeError):
                continue
        data = dumps(doc)
        # 安全网：重新解析并逐字段比对，任何不一致都拒绝落盘
        back = loads(data)
        if not _deep_eq(doc, back):
            raise MarshalError("回写自检失败：序列化结果与内存结构不一致，已拒绝写入")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return n


def _ctx(expr: str) -> str:
    parts = [p for p in expr.replace("{", "").replace("}", "").split(".") if p]
    return "/".join(parts[-3:])