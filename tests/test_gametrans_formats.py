"""游戏汉化格式扩展回归测试。

覆盖本轮新增能力：编码自动探测与保留、占位符规则扩展、内容嗅探消歧、
六种新格式适配器（PO/XML/YAML/INI/Lua/Apple .strings）的抽取与精确回写，
以及它们接入 Project 后的端到端抽译回写还原。

不依赖真实游戏、模型或网络。运行：
    python -m unittest tests.test_gametrans_formats -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tools.gametrans.adapters import pick  # noqa: E402
from tools.gametrans.adapters.apple_strings import AppleStringsAdapter  # noqa: E402
from tools.gametrans.adapters.ini_table import IniAdapter  # noqa: E402
from tools.gametrans.adapters.lua_table import LuaAdapter  # noqa: E402
from tools.gametrans.adapters.po_table import PoAdapter  # noqa: E402
from tools.gametrans.adapters.xml_table import XmlAdapter  # noqa: E402
from tools.gametrans.adapters.yaml_table import YamlAdapter  # noqa: E402
from tools.gametrans.encoding import (detect, write_text)  # noqa: E402
from tools.gametrans.guard import check, tokens  # noqa: E402
from tools.gametrans.project import Project  # noqa: E402


class MarkTranslator:
    """可复现的假翻译器：给每条文本加前缀，不出网不加载模型。"""

    name = "mark"
    batch_size = 8

    def __init__(self, prefix: str = "译:"):
        self.prefix = prefix
        self.calls: list = []

    def translate_batch(self, texts, target="zh", source="en"):
        self.calls.append((list(texts), target, source))
        return [self.prefix + t for t in texts]

    def describe(self):
        return "mark"


def _roundtrip(ad, filename: str, content: str, encoding: str = "utf-8"):
    """抽 → 按 path 回写 → 返回 (units, 回写文本, 临时目录)。调用方负责 cleanup。"""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    src = root / filename
    src.write_bytes(content.encode(encoding) if isinstance(content, str) else content)
    units, doc = ad.extract(src, filename)
    tr = {u.path: "译:" + u.source for u in units}
    out = root / ("out_" + filename)
    n = ad.repack(doc, tr, out)
    return tmp, units, n, out.read_bytes().decode(encoding)


class TestEncoding(unittest.TestCase):
    def test_utf8_and_bom(self):
        r = detect("Hello 世界".encode("utf-8"))
        self.assertEqual((r.codec, r.bom), ("utf-8", b""))
        self.assertEqual(r.text, "Hello 世界")
        with_bom = b"\xef\xbb\xbf" + "Start Game".encode("utf-8")
        r = detect(with_bom)
        self.assertEqual(r.codec, "utf-8")
        self.assertTrue(r.bom.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(r.text, "Start Game")
        self.assertEqual(r.encode(), with_bom)  # 往返字节一致

    def test_legacy_encodings_and_roundtrip(self):
        cases = [
            ("はじめる", "cp932"),
            ("开始游戏", "gb18030"),
            ("Café — résumé naïf", "cp1252"),  # 含非 ASCII，utf-8 严格解码必失败
        ]
        for text, enc in cases:
            raw = text.encode(enc)
            r = detect(raw)
            self.assertEqual(r.codec, enc, f"{text} / {enc} → {r.codec}")
            self.assertEqual(r.text, text)
            self.assertEqual(r.encode(), raw)

    def test_utf16_bom_endianness(self):
        for codec, bom in (("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
            raw = bom + "Quit Game".encode(codec)
            r = detect(raw)
            self.assertEqual(r.text, "Quit Game")
            self.assertEqual(r.encode(), raw)

    def test_write_preserves_bom_and_eol(self):
        tf = detect(b"\xef\xbb\xbf" + b"line1\r\nline2")
        self.assertEqual(tf.eol, "\r\n")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "f.txt"
            write_text(p, tf, "line1\r\n译")
            raw = p.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"\r\n", raw)


class TestPlaceholderExtensions(unittest.TestCase):
    def test_new_placeholder_forms_recognized(self):
        cases = [
            r"Gold %(name)s", r"Hi {{user}}", r"Hello <%= name %>",
            r"Attack #{damage}", r"\u4F60", r"\u{1F600}", r"\x41",
        ]
        for s in cases:
            self.assertTrue(tokens(s), f"未识别占位符：{s}")

    def test_named_gettext_token_includes_format_spec(self):
        self.assertEqual(tokens(r"Gold %(name)s"), [r"%(name)s"])

    def test_new_placeholders_must_be_preserved(self):
        src = r"Gold %(name)s {{user}} #{dmg} \u4F60"
        dst = r"金币 %(name)s {{user}} #{dmg} \u4F60"
        self.assertTrue(check(src, dst).ok, check(src, dst).issues)
        broken = r"金币 {{user}} #{dmg} \u4F60"
        self.assertEqual(check(src, broken).severity, "reject")

    def test_existing_placeholder_behavior_unchanged(self):
        src = "Gold: {0} {0} %s %2$d <color=#fff>Hi</color> [name] ${p} #v# __T__ <T> &amp; \\n"
        dst = "金币：{0} {0} %s %2$d <color=#fff>你好</color> [name] ${p} #v# __T__ <T> &amp; \\n"
        self.assertTrue(check(src, dst).ok, check(src, dst).issues)
        self.assertEqual(check(src, dst.replace(" {0}", "", 1)).severity, "reject")


class TestSniffing(unittest.TestCase):
    def test_apple_vs_plain_strings(self):
        with tempfile.TemporaryDirectory() as td:
            apple = Path(td) / "a.strings"
            apple.write_text('"Start" = "Start Game";\n"Quit" = "Quit";\n', encoding="utf-8")
            plain = Path(td) / "b.strings"
            plain.write_text("Open Menu\nQuit Game\n", encoding="utf-8")
            self.assertEqual(pick(apple).name, "apple_strings")
            self.assertEqual(pick(plain).name, "text")

    def test_extension_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            for ext, want in ((".po", "po"), (".pot", "po"), (".xml", "xml"),
                              (".resx", "xml"), (".yaml", "yaml"), (".yml", "yaml"),
                              (".ini", "ini"), (".cfg", "ini"), (".lua", "lua")):
                p = Path(td) / ("f" + ext)
                p.write_text("x", encoding="utf-8")
                self.assertEqual(pick(p).name, want, ext)

    def test_no_adapter_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(pick(Path(td) / "f.unknown"))


class TestNewAdapters(unittest.TestCase):
    def test_po_extract_and_repack(self):
        body = ('msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgctxt "menu"\nmsgid "Start Game"\nmsgstr ""\n\n'
                'msgid "Gold: {0}"\nmsgstr ""\n')
        tmp, units, n, back = _roundtrip(PoAdapter(), "m.po", body)
        try:
            self.assertEqual(len(units), 2)
            self.assertEqual(n, 2)
            self.assertEqual([u.source for u in units], ["Start Game", "Gold: {0}"])
            self.assertIn('msgstr "译:Start Game"', back)
            self.assertIn('msgstr "译:Gold: {0}"', back)
            self.assertIn('msgctxt "menu"', back)  # 注释/上下文未动
        finally:
            tmp.cleanup()

    def test_po_plural_uses_plural_source(self):
        body = ('msgid "apple"\nmsgid_plural "apples"\nmsgstr[0] ""\nmsgstr[1] ""\n')
        tmp, units, n, back = _roundtrip(PoAdapter(), "m.po", body)
        try:
            self.assertEqual([u.source for u in units], ["apple", "apples"])
            self.assertIn('msgstr[0] "译:apple"', back)
            self.assertIn('msgstr[1] "译:apples"', back)
        finally:
            tmp.cleanup()

    def test_po_skips_fuzzy_and_header(self):
        body = ('#, fuzzy\nmsgid "Skip Me"\nmsgstr ""\n\n'
                'msgid "Keep Me"\nmsgstr ""\n')
        tmp, units, _n, _back = _roundtrip(PoAdapter(), "m.po", body)
        try:
            self.assertEqual([u.source for u in units], ["Keep Me"])
        finally:
            tmp.cleanup()

    def test_xml_string_and_resx(self):
        for fname, body, want in (
            ("s.xml", '<resources>\n <string name="start">Start Game</string>\n</resources>\n',
             '<string name="start">译:Start Game</string>'),
            ("r.resx", '<root>\n <data name="Start"><value>Start Game</value></data>\n</root>\n',
             '<value>译:Start Game</value>'),
        ):
            tmp, units, n, back = _roundtrip(XmlAdapter(), fname, body)
            try:
                self.assertEqual(len(units), 1, fname)
                self.assertEqual(n, 1)
                self.assertIn(want, back)
                self.assertIn('name="', back)  # 属性未动
            finally:
                tmp.cleanup()

    def test_yaml_preserves_comment_and_indent(self):
        body = 'menu:\n  start: "Start Game"  # 主菜单\n  quit: Quit Game\n'
        tmp, units, n, back = _roundtrip(YamlAdapter(), "u.yaml", body)
        try:
            self.assertEqual(len(units), 2)
            self.assertEqual(n, 2)
            self.assertIn('start: "译:Start Game"  # 主菜单', back)
            self.assertIn('  quit: 译:Quit Game', back)
        finally:
            tmp.cleanup()

    def test_ini_preserves_section_and_comment(self):
        body = '[Menu]\nStart=Start Game\n; note\nQuit = Quit Game\n'
        tmp, units, n, back = _roundtrip(IniAdapter(), "c.ini", body)
        try:
            self.assertEqual(len(units), 2)
            self.assertIn('Start=译:Start Game', back)
            self.assertIn('Quit = 译:Quit Game', back)
            self.assertIn('; note', back)
            self.assertIn('[Menu]', back)
        finally:
            tmp.cleanup()

    def test_lua_preserves_syntax(self):
        body = 'local L = {\n  start = "Start Game",\n  ["quit"] = "Quit Game",\n}\n'
        tmp, units, n, back = _roundtrip(LuaAdapter(), "l.lua", body)
        try:
            self.assertEqual(len(units), 2)
            self.assertIn('start = "译:Start Game",', back)
            self.assertIn('["quit"] = "译:Quit Game",', back)
        finally:
            tmp.cleanup()

    def test_apple_strings_preserves_syntax(self):
        body = '"Start" = "Start Game";\n/* c */\n"Gold" = "Gold: %@";\n'
        tmp, units, n, back = _roundtrip(AppleStringsAdapter(), "L.strings", body)
        try:
            self.assertEqual(len(units), 2)
            self.assertIn('"Start" = "译:Start Game";', back)
            self.assertIn('/* c */', back)
            self.assertIn('"译:Gold: %@"', back)  # 占位符 %@ 在译文值里原样保留
        finally:
            tmp.cleanup()

    def test_cp932_file_extract_and_repack_preserves_encoding(self):
        # YAML 的 cp932 日文：探测 → 抽取 → 回写仍为 cp932。
        # 译文用 cp932 可编码的日文，专门验证「原编码保留」。
        raw = "menu:\n  start: \"はじめる\"\n".encode("cp932")
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            src = root / "u.yaml"
            src.write_bytes(raw)
            ad = YamlAdapter()
            units, doc = ad.extract(src, "u.yaml")
            self.assertEqual(len(units), 1)
            self.assertEqual(units[0].source, "はじめる")
            out = root / "out_u.yaml"
            ad.repack(doc, {units[0].path: "はじめる！"}, out)
            self.assertEqual(detect(out.read_bytes()).codec, "cp932")
            self.assertIn("はじめる！", out.read_bytes().decode("cp932"))
        finally:
            tmp.cleanup()

    def test_unencodable_translation_degrades_to_utf8_not_crash(self):
        # cp932 原文翻成中文（"译" 无法用 cp932 表示）：应优雅升级到 UTF-8，
        # 而不是让整个补丁崩在 UnicodeEncodeError 上。
        raw = "menu:\n  start: \"はじめる\"\n".encode("cp932")
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            src = root / "u.yaml"
            src.write_bytes(raw)
            ad = YamlAdapter()
            units, doc = ad.extract(src, "u.yaml")
            out = root / "out_u.yaml"
            ad.repack(doc, {units[0].path: "译:开始"}, out)  # 不抛异常
            data = out.read_bytes()
            self.assertTrue(data.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
            self.assertIn("译:开始", data.decode("utf-8-sig"))
        finally:
            tmp.cleanup()


class TestProjectIntegration(unittest.TestCase):
    def test_end_to_end_all_new_formats(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        game, work = root / "game", root / "work"
        loc = game / "loc"
        loc.mkdir(parents=True)
        (loc / "m.po").write_text('msgid "Start Game"\nmsgstr ""\n', encoding="utf-8")
        (loc / "s.xml").write_text('<string name="a">Gold: {0}</string>', encoding="utf-8")
        (loc / "u.yaml").write_text('quit: Quit Game\n', encoding="utf-8")
        (loc / "c.ini").write_text('[Menu]\nLoad=Load Game\n', encoding="utf-8")
        (loc / "l.lua").write_text('g = "Open Menu"\n', encoding="utf-8")
        (loc / "L.strings").write_text('"k" = "Save Game";\n', encoding="utf-8")
        try:
            proj = Project(game, work)
            units = proj.extract()
            self.assertEqual(len(units), 6)
            self.assertTrue((work / "extract-report.md").exists())
            report = (work / "extract-report.md").read_text(encoding="utf-8")
            for name in ("m.po", "s.xml", "u.yaml", "c.ini", "l.lua", "L.strings"):
                self.assertIn(name, report)
            recs = proj.translate(MarkTranslator())
            self.assertEqual(len(recs), 6)
            self.assertTrue(proj.validate()["gate_ok"])
            zp = proj.build()
            written, skipped = proj.apply(zp)
            self.assertEqual((written, skipped), (6, 0))
            # 抽查一个 Apple .strings 已回写
            written_text = (loc / "L.strings").read_text(encoding="utf-8")
            self.assertIn("译:", written_text)
            self.assertEqual(proj.restore(), 6)
            self.assertNotIn("译:", (loc / "L.strings").read_text(encoding="utf-8"))
        finally:
            tmp.cleanup()

    def test_extract_report_records_skipped_files(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        game, work = root / "game", root / "work"
        game.mkdir()
        # 一个 JSON 语法坏掉：应记录到报告而不是拖垮整包
        (game / "bad.json").write_text("{ not json", encoding="utf-8")
        (game / "good.txt").write_text("Start Game\n", encoding="utf-8")
        try:
            proj = Project(game, work)
            units = proj.extract()
            self.assertEqual(len(units), 1)
            report = (work / "extract-report.md").read_text(encoding="utf-8")
            self.assertIn("bad.json", report)
            self.assertIn("解析失败", report)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
