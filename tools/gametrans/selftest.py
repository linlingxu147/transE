"""离线自检：合成 Marshal / locres 文件，验证读写往返与抽取规则。

不依赖任何真实游戏资源，随时可跑：
    python -m tools.gametrans selftest
"""
from __future__ import annotations

import struct
import tempfile
from pathlib import Path

from .adapters.locres import (FString, LocresAdapter, LocresError, parse,
                              serialize)
from .adapters.marshal_rb import (Bignum, Float, MarshalAdapter, MarshalError,
                                  RbObject, Str, UserClass, dumps, loads)
from .units import Sym


def _s(text: str) -> Str:
    return Str(text.encode("utf-8"), {Sym("E"): True})


def _cmd(code: int, params: list) -> RbObject:
    o = RbObject(Sym("RPG::EventCommand"))
    o.ivars[Sym("@code")] = code
    o.ivars[Sym("@indent")] = 0
    o.ivars[Sym("@parameters")] = params
    return o


def _fake_map() -> RbObject:
    shared = _s("Shared line.")
    ev = RbObject(Sym("RPG::Event"))
    ev.ivars[Sym("@id")] = 1
    ev.ivars[Sym("@name")] = _s("EV001")
    ev.ivars[Sym("@pages")] = [None]
    lst = [
        _cmd(401, [shared]),                       # 对话行
        _cmd(401, [_s("The gate is sealed.")]),
        _cmd(102, [[_s("Fight"), _s("Flee")], 1, 0, 2, 0]),  # 选项
        _cmd(355, [_s("$game_party.add_item(1, 1)")]),        # 脚本，应跳过
        _cmd(401, [shared]),                       # 共享对象，触发 @ 链接
    ]
    ev.ivars[Sym("@list")] = lst
    m = RbObject(Sym("RPG::Map"))
    m.ivars[Sym("@display_name")] = _s("Ashen Vale")
    m.ivars[Sym("@events")] = {1: ev}
    m.ivars[Sym("@width")] = 17
    m.ivars[Sym("@height")] = 13
    m.ivars[Sym("@tileset_id")] = 1
    m.ivars[Sym("@bgm")] = None
    m.ivars[Sym("@note")] = _s("designer note <skip>")
    tone = UserClass(Sym("RPG::Tone"), struct.pack("<4d", 0, 0, 0, 0))
    m.ivars[Sym("@tone")] = tone
    m.ivars[Sym("@parallax_name")] = _s("BlueSky")   # _name 后缀，应跳过
    m.ivars[Sym("@scroll_rate")] = Float(b"1.5")
    m.ivars[Sym("@big")] = Bignum("+", struct.pack("<2H", 1, 1))
    return m


def test_marshal() -> list[str]:
    errs: list[str] = []
    root = _fake_map()
    data = dumps(root)
    # 1) 恒等往返：读回再写，字节必须完全一致
    back = loads(data)
    if dumps(back) != data:
        errs.append("Marshal 恒等往返字节不一致")
    # 2) 抽取规则
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "Map001.rvdata2"
        p.write_bytes(data)
        units, doc = MarshalAdapter().extract(p, "Map001.rvdata2")
        texts = {u.source for u in units}
        if "The gate is sealed." not in texts:
            errs.append("Marshal 漏抽对话行")
        if "Ashen Vale" not in texts:
            errs.append("Marshal 漏抽地图显示名")
        if "Fight" not in texts or "Flee" not in texts:
            errs.append("Marshal 漏抽选项")
        if any("$game_party" in t for t in texts):
            errs.append("Marshal 误抽脚本")
        if any("BlueSky" in t for t in texts):
            errs.append("Marshal 误抽资源名")
        if any("designer note" in t for t in texts):
            errs.append("Marshal 误抽 note")
        # 3) 回写 + 自检
        tr = {u.path: "译文：" + u.source for u in units}
        out = Path(td) / "out.rvdata2"
        n = MarshalAdapter().repack(doc, tr, out)
        if n != len(units):
            errs.append(f"Marshal 回写条数不符 {n}/{len(units)}")
        reread = loads(out.read_bytes())
        ev = reread.ivars[Sym("@events")][1]
        line = ev.ivars[Sym("@list")][1].ivars[Sym("@parameters")][0]
        if line.text != "译文：The gate is sealed.":
            errs.append("Marshal 回写内容不符")
        if line.ivars.get(Sym("E")) is not True:
            errs.append("Marshal 回写未标记 UTF-8")
    return errs


def _fake_locres(version: int) -> dict:
    def key(k: str, text: str, h: int = 0) -> dict:
        return {"key": FString.from_text(k), "hash": h if version >= 2 else None,
                "src_hash": 0x12345678, "index": -1, "text": text, "inline": None}
    ns = {"name": FString.from_text("GameUI"),
          "hash": 0xAABBCCDD if version >= 2 else None,
          "keys": [key("Start", "Start Game", 1),
                   key("Quit", "Quit", 2),
                   key("Gold", "Gold: {0}", 3)]}
    ns2 = {"name": FString.from_text(""),
           "hash": 0 if version >= 2 else None,
           "keys": [key("Hello", "你好世界", 4)]}   # 含中文，走 UTF-16
    return {"version": version, "has_magic": version >= 1, "namespaces": [ns, ns2],
            "lut": [], "refcounts": [], "entries_count": 4, "_raw": b""}


def test_locres() -> list[str]:
    errs: list[str] = []
    for v in (0, 1, 2, 3):
        doc = _fake_locres(v)
        data = serialize(doc)
        parsed = parse(data)
        if parsed["version"] != v:
            errs.append(f"locres v{v} 版本解析错误")
        # 恒等：再序列化一次应字节一致
        if serialize(parsed) != data:
            errs.append(f"locres v{v} 恒等往返字节不一致")
        texts = [e["text"] for ns in parsed["namespaces"] for e in ns["keys"]]
        if "Start Game" not in texts or "你好世界" not in texts:
            errs.append(f"locres v{v} 文本解析错误")
    # 抽取 + 回写（v2）
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "Game.locres"
        p.write_bytes(serialize(_fake_locres(2)))
        units, doc = LocresAdapter().extract(p, "Game.locres")
        if len(units) != 4:
            errs.append(f"locres 抽取条数 {len(units)} != 4")
        tr = {u.path: "译：" + u.source for u in units}
        out = Path(td) / "out.locres"
        LocresAdapter().repack(doc, tr, out)
        back = parse(out.read_bytes())
        got = [e["text"] for ns in back["namespaces"] for e in ns["keys"]]
        if not all(t.startswith("译：") for t in got):
            errs.append("locres 回写内容不符")
        # 哈希必须原样保留
        if back["namespaces"][0]["hash"] != 0xAABBCCDD:
            errs.append("locres 命名空间哈希被改动")
    return errs


def test_text_formats() -> list[str]:
    """新增文本/配置/脚本适配器：抽取 + 按 path 回写 + 原编码保留 + 嗅探消歧。"""
    errs: list[str] = []
    from .adapters.ini_table import IniAdapter
    from .adapters.lua_table import LuaAdapter
    from .adapters.po_table import PoAdapter
    from .adapters.xml_table import XmlAdapter
    from .adapters.yaml_table import YamlAdapter
    from .adapters import pick

    cases = [
        ("po", PoAdapter(), "messages.po",
         'msgctxt "menu"\nmsgid "Start Game"\nmsgstr ""\n\nmsgid "Gold: {0}"\nmsgstr ""\n'),
        ("xml", XmlAdapter(), "strings.xml",
         '<resources>\n <string name="start">Start Game</string>\n</resources>\n'),
        ("yaml", YamlAdapter(), "ui.yaml", 'menu:\n  start: "Start Game"\n  quit: Quit Game\n'),
        ("ini", IniAdapter(), "config.ini", '[Menu]\nStart=Start Game\nQuit = Quit Game\n'),
        ("lua", LuaAdapter(), "lang.lua", 'local L = {\n  start = "Start Game",\n}\n'),
    ]
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for name, ad, fname, body in cases:
            p = root / fname
            p.write_text(body, encoding="utf-8")
            units, doc = ad.extract(p, fname)
            if not units:
                errs.append(f"{name} 未抽到任何单元")
                continue
            tr = {u.path: "译：" + u.source for u in units}
            out = root / ("out_" + fname)
            if ad.repack(doc, tr, out) != len(units):
                errs.append(f"{name} 回写条数不符")
            back = out.read_text(encoding="utf-8")
            if any(("译：" + u.source) not in back for u in units):
                errs.append(f"{name} 回写内容缺失")
        # cp932 编码的 INI：探测 + 原编码回写
        p = root / "jp.ini"
        p.write_bytes("[Menu]\nStart=はじめる\n".encode("cp932"))
        from .encoding import read_text as read_text_detected, write_text as write_text_detected
        tf = read_text_detected(p)
        if tf.codec != "cp932":
            errs.append(f"cp932 探测错误：{tf.codec}")
        # 用 cp932 可编码的日文改写，验证回写仍用 cp932（编码字节保留）
        write_text_detected(p, tf, tf.text.replace("はじめる", "はじめる！"))
        if "はじめる！".encode("cp932") not in p.read_bytes():
            errs.append("cp932 回写编码未保留")
        # .strings 嗅探消歧
        apple = root / "Apple.strings"
        apple.write_text('"k" = "Hello";\n', encoding="utf-8")
        plain = root / "Plain.strings"
        plain.write_text("Open Menu\nQuit Game\n", encoding="utf-8")
        if pick(apple).name != "apple_strings":
            errs.append("Apple .strings 嗅探未命中")
        if pick(plain).name != "text":
            errs.append("逐行 .strings 被误判为 Apple 格式")
    return errs


def run() -> int:
    all_errs: list[str] = []
    for name, fn in (("marshal", test_marshal), ("locres", test_locres),
                     ("text_formats", test_text_formats)):
        try:
            errs = fn()
        except (MarshalError, LocresError) as e:
            errs = [f"{name} 异常：{e}"]
        except Exception as e:
            errs = [f"{name} 未预期异常：{type(e).__name__}: {e}"]
        if errs:
            all_errs += errs
            print(f"[FAIL] {name}")
            for e in errs:
                print(f"   - {e}")
        else:
            print(f"[ OK ] {name}")
    if all_errs:
        print(f"\n自检未通过：{len(all_errs)} 项")
        return 1
    print("\n自检全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())