"""游戏文件预翻译全流程回归测试。

覆盖文案加载、占位符/变量、特殊字符、长文本、缺译、译文替换（人工覆盖）、
多语言切换，以及游戏汉化页在 offscreen 下的显示链路。
不依赖真实游戏、模型或网络。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tools.gametrans.guard import check, repair  # noqa: E402
from tools.gametrans.project import Project  # noqa: E402
from tools.gametrans.translator import OpenAITranslator  # noqa: E402


def seed_game(root: Path) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "strings.json").write_text(json.dumps({
        "ui": {"start": "Start Game", "save": "Save Game"},
        "items": [{"name": "Potion", "desc": "Restores {0} HP."}],
    }, ensure_ascii=False), encoding="utf-8")
    (root / "data" / "lang.csv").write_text(
        "key,en\nstart,Start Game\nquit,Quit Game\n", encoding="utf-8")
    (root / "data" / "script.txt").write_text(
        "Open Menu\n\x01Hidden Marker\nThe gate is sealed.\n", encoding="utf-8")


class MarkTranslator:
    """可复现的假翻译器：记录每次调用，并把标签写进译文。"""

    name = "mark"
    batch_size = 8

    def __init__(self, prefix: str = "译:"):
        self.prefix = prefix
        self.calls: list[tuple[list[str], str, str]] = []

    def translate_batch(self, texts, target="zh", source="en"):
        self.calls.append((list(texts), target, source))
        return [self.prefix + t for t in texts]

    def describe(self):
        return "mark"


def scenario(seed=True):
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    game, work = root / "game", root / "work"
    if seed:
        seed_game(game)
    return tmp, game, work


class TestPlaceholdersAndSpecialChars(unittest.TestCase):
    def test_placeholder_multiset_all_forms(self):
        src = ("Gold: {0} {0} %s %2$d <color=#fff>Hi</color> "
               "[name] ${player} #var# __TOKEN__ <TOKEN> &amp; \\n")
        dst = ("金币：{0} {0} %s %2$d <color=#fff>你好</color> "
               "[name] ${player} #var# __TOKEN__ <TOKEN> &amp; \\n")
        self.assertTrue(check(src, dst).ok, check(src, dst).issues)
        missing = dst.replace(" {0}", "", 1)
        v = check(src, missing)
        self.assertEqual(v.severity, "reject")
        self.assertTrue(any("{0}" in i for i in v.issues), v.issues)
        extra = check("{0} HP", "{0} {0} HP")
        self.assertEqual(extra.severity, "reject")
        self.assertTrue(any("多出占位符" in i for i in extra.issues), extra.issues)

    def test_repair_only_closes_tags_in_source_order(self):
        fixed, notes = repair("<color=#fff>Hi</color>", "你好<color=#fff>")
        self.assertEqual(fixed, "你好<color=#fff></color>")
        self.assertTrue(notes)
        # 开标签、占位符都不自动补：补在哪没有依据
        fixed, notes = repair("Gold {0}", "金币")
        self.assertEqual(fixed, "金币")
        self.assertFalse(notes)
        fixed, notes = repair("<b>Hi</b>", "你好")
        self.assertEqual(fixed, "你好")
        self.assertFalse(notes)

    def test_control_chars_and_line_separators_kept_verbatim(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "raw.txt").write_text(
                "Open Menu\n\x01Hidden\x02\nA\u2028B\nC\x85D\n", encoding="utf-8")
            proj = Project(game, work)
            proj.extract()
            tr = MarkTranslator()
            recs = {r["uid"]: r for r in proj.translate(tr)}
            verbatim = [r for r in recs.values() if r["engine"] == "verbatim"]
            self.assertGreaterEqual(len(verbatim), 3, recs)
            for r in verbatim:
                self.assertEqual(r["src"], r["dst"])
                self.assertEqual(r["severity"], "ok")
        finally:
            tmp.cleanup()

    def test_special_characters_survive_build_apply_restore(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            payload = {"dialog": [
                "He said \"Run!\" \\ path: C:\\Games\\A",
                "<color=#fff>Save</color> &amp; Quit",
                "emoji 🗡️ / 中文 / newline\nsecond",
            ]}
            (game / "data" / "strings.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            before = (game / "data" / "strings.json").read_bytes()
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator())
            self.assertTrue(proj.validate()["gate_ok"])
            zip_path = proj.build()
            written, skipped = proj.apply(zip_path)
            self.assertEqual((written, skipped), (1, 0))
            after = json.loads((game / "data" / "strings.json").read_text(encoding="utf-8"))
            for a, b in zip(payload["dialog"], after["dialog"]):
                self.assertTrue(b.startswith("译:"), b)
                self.assertIn(a.replace("\n", ""), b.replace("\n", ""))
            self.assertEqual(proj.restore(), 1)
            self.assertEqual((game / "data" / "strings.json").read_bytes(), before)
        finally:
            tmp.cleanup()


class TestMissingTranslations(unittest.TestCase):
    def test_missing_records_are_reported(self):
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            units = proj.extract()
            report = proj.validate()
            self.assertEqual(report["translated"], 0)
            self.assertEqual(report["missing"], len(units))
            self.assertIn("missing", json.loads((work / "report.json").read_text(encoding="utf-8")))
        finally:
            tmp.cleanup()

    def test_empty_translation_falls_back_and_never_crashes(self):
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            proj.extract()

            class Empty(MarkTranslator):
                def translate_batch(self, texts, target="zh", source="en"):
                    self.calls.append((list(texts), target, source))
                    return ["", "   "] + list(texts)[2:]

            recs = proj.translate(Empty())
            self.assertEqual(len(recs), len(proj.translations()))
            for r in recs:
                self.assertTrue(r["dst"].strip())
            self.assertTrue(proj.validate()["gate_ok"])
        finally:
            tmp.cleanup()

    def test_partial_translation_keeps_original_for_missing(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "s.txt").write_text("Alpha\nBeta\n", encoding="utf-8")
            proj = Project(game, work)
            proj.extract()

            class Half(MarkTranslator):
                def translate_batch(self, texts, target="zh", source="en"):
                    return ["译:Alpha"] + [""] * (len(texts) - 1)

            proj.translate(Half())
            zip_path = proj.build()
            import zipfile
            with zipfile.ZipFile(zip_path) as z:
                out = z.read("data/s.txt").decode("utf-8")
            self.assertIn("译:Alpha", out)
            self.assertIn("Beta", out)
        finally:
            tmp.cleanup()


class TestLanguageSwitch(unittest.TestCase):
    def test_resume_detects_source_text_change_at_same_path(self):
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator("old:"))
            data = json.loads((game / "data" / "strings.json").read_text(encoding="utf-8"))
            data["ui"]["start"] = "Quit Game"
            (game / "data" / "strings.json").write_text(json.dumps(data), encoding="utf-8")
            proj.extract()
            fresh = MarkTranslator("new:")
            proj.translate(fresh)
            rec = next(r for r in proj.translations().values() if r["path"] == "ui.start")
            self.assertEqual(rec["src"], "Quit Game")
            self.assertTrue(rec["dst"].startswith("new:Quit Game"), rec)
            self.assertTrue(fresh.calls, "源文变了却仍然跳过翻译")
        finally:
            tmp.cleanup()

    def test_source_language_switch_invalidates_stale_results(self):
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator("en:"), "zh", "en")
            ja = MarkTranslator("ja:")
            proj.translate(ja, "zh", "ja")
            self.assertTrue(ja.calls, "切换源语言后仍然复用了旧译文")
            self.assertTrue(all(r["dst"].startswith("ja:")
                                for r in proj.translations().values() if r["engine"] == "model"))
            self.assertTrue(any(r["engine"] == "verbatim" for r in proj.translations().values()))
        finally:
            tmp.cleanup()

    def test_non_chinese_target_not_false_positive(self):
        self.assertTrue(check("Save Game", "Сохранить игру", target="ru").ok,
                        check("Save Game", "Сохранить игру", target="ru").issues)
        self.assertTrue(check("Save Game", "セーブゲーム", target="ja").ok)
        self.assertTrue(check("你好世界", "Hello world", target="en").ok)
        # 目标中文时原有规则仍然生效
        self.assertEqual(check("Save Game", "Save Game", target="zh").severity, "review")

    def test_project_root_rebind_only_when_requested(self):
        tmp, game, work = scenario()
        try:
            Project(game, work)
            other = Path(tmp.name) / "other-game"
            other.mkdir()
            self.assertEqual(Project(".", work).root, game.resolve())  # 命令行行为不变
            self.assertEqual(Project(other, work, rebind_root=True).root, other.resolve())
        finally:
            tmp.cleanup()

    def test_openai_prompt_uses_selected_languages(self):
        tr = OpenAITranslator(base_url="http://127.0.0.1:1/v1", api_key="k")
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content":
                    json.dumps(["Сохранить"])}}]}).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            captured["body"] = req.data.decode("utf-8")
            return Resp()

        with mock.patch("tools.gametrans.translator.urllib.request.urlopen", fake_urlopen):
            tr.translate_batch(["Save Game"], "ru", "en")
        system = json.loads(captured["body"])["messages"][0]["content"]
        self.assertIn("俄文", system)
        self.assertNotIn("译成简体中文", system)


class TestOverridesAndBuild(unittest.TestCase):
    def test_override_applies_to_validate_and_build_without_retranslate(self):
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator())
            uid = next(r["uid"] for r in proj.translations().values()
                       if r["path"] == "ui.start")
            (work / "overrides.json").write_text(
                json.dumps({uid: {"dst": "手动开始"}}, ensure_ascii=False), encoding="utf-8")
            report = proj.validate()
            self.assertTrue(report["gate_ok"])
            self.assertEqual(proj.translations()[uid]["dst"], "手动开始")
            zip_path = proj.build()
            import zipfile
            with zipfile.ZipFile(zip_path) as z:
                out = z.read("data/strings.json").decode("utf-8")
            self.assertIn("手动开始", out)
            self.assertNotIn("译:Start Game", out)
        finally:
            tmp.cleanup()

    def test_override_repairs_reject_without_retranslate(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "s.txt").write_text("Gold: {0}\n", encoding="utf-8")
            proj = Project(game, work)
            proj.extract()

            class Dropping(MarkTranslator):
                def translate_batch(self, texts, target="zh", source="en"):
                    return ["金币：" for _ in texts]

            proj.translate(Dropping())
            self.assertEqual(proj.validate()["reject"], 1)
            uid = next(iter(proj.translations()))
            (work / "overrides.json").write_text(
                json.dumps({uid: {"dst": "金币：{0}"}}, ensure_ascii=False), encoding="utf-8")
            report = proj.validate()
            self.assertEqual(report["reject"], 0)
            self.assertTrue(report["gate_ok"])
        finally:
            tmp.cleanup()

    def test_override_survives_resume(self):
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator())
            uid = next(r["uid"] for r in proj.translations().values()
                       if r["path"] == "ui.start")
            (work / "overrides.json").write_text(
                json.dumps({uid: {"dst": "人工译文"}}, ensure_ascii=False), encoding="utf-8")
            tr = MarkTranslator("again:")
            proj.translate(tr)
            self.assertEqual(proj.translations()[uid]["dst"], "人工译文")
            self.assertNotIn("Start Game", [x for call in tr.calls for x in call[0]])
        finally:
            tmp.cleanup()


class TestOverrideStillReject(unittest.TestCase):
    """人工覆盖只换译文、不豁免规则：改不彻底时必须继续显示 reject。"""

    def _one_unit(self, src: str, dst: str):
        tmp, game, work = scenario(seed=False)
        (game / "data").mkdir(parents=True)
        (game / "data" / "s.txt").write_text(src + "\n", encoding="utf-8")
        proj = Project(game, work)
        proj.extract()

        class Fixed(MarkTranslator):
            def translate_batch(self, texts, target="zh", source="en"):
                self.calls.append((list(texts), target, source))
                return [dst for _ in texts]

        proj.translate(Fixed())
        uid = next(iter(proj.translations()))
        return tmp, work, proj, uid

    def _override(self, work: Path, uid: str, dst: str) -> None:
        (work / "overrides.json").write_text(
            json.dumps({uid: {"dst": dst}}, ensure_ascii=False), encoding="utf-8")

    def test_partial_override_keeps_reject_then_full_fix_clears_it(self):
        tmp, work, proj, uid = self._one_unit("Gold: {0} <b>Hi</b>", "金币")
        try:
            self.assertEqual(proj.translations()[uid]["severity"], "reject")
            # 只把 {0} 补回来，<b>/</b> 仍缺：占位符规则没过，依旧 reject
            self._override(work, uid, "金币：{0} 你好")
            r = proj.validate()
            self.assertEqual(r["reject"], 1)
            self.assertFalse(r["gate_ok"])
            issues = proj.translations()[uid]["issues"]
            self.assertTrue(any("缺失占位符" in i and "<b>" in i for i in issues), issues)
            self.assertTrue(any("缺失占位符" in i and "</b>" in i for i in issues), issues)
            # 全部补齐才放行
            self._override(work, uid, "金币：{0} <b>你好</b>")
            r = proj.validate()
            self.assertEqual(r["reject"], 0)
            self.assertTrue(r["gate_ok"])
            self.assertEqual(proj.translations()[uid]["severity"], "ok")
        finally:
            tmp.cleanup()

    def test_same_text_override_retriggers_gate(self):
        """记录里的 dst 已合法、severity 却停在旧的 reject：覆写同文也要重新守门。"""
        tmp, work, proj, uid = self._one_unit("Gold: {0}", "金币：{0}")
        try:
            rec = proj.translations()[uid]
            self.assertEqual(rec["severity"], "ok")
            stale = dict(rec, severity="reject", issues=["缺失占位符 '{0}'×1"])
            (work / "translations.jsonl").write_text(
                json.dumps(stale, ensure_ascii=False) + "\n", encoding="utf-8")
            self.assertEqual(proj.validate()["reject"], 1)
            # 用户把译文原样确认一遍（内容没变），也该按当前规则重判
            self._override(work, uid, rec["dst"])
            r = proj.validate()
            self.assertEqual(r["reject"], 0, proj.translations()[uid])
            self.assertTrue(r["gate_ok"])
            self.assertEqual(proj.translations()[uid]["issues"], [])
        finally:
            tmp.cleanup()

    def test_malformed_override_entries_are_ignored_not_masking(self):
        """overrides.json 里混入 null / 缺 dst 的对象 / 已不存在的 uid，不能崩也不能洗白。"""
        tmp, work, proj, uid = self._one_unit("Gold: {0}", "金币")
        try:
            self.assertEqual(proj.validate()["reject"], 1)
            (work / "overrides.json").write_text(json.dumps({
                uid: None,
                "0123456789abcdef": {"dst": "幽灵译文"},
            }, ensure_ascii=False), encoding="utf-8")
            r = proj.validate()
            self.assertEqual(r["reject"], 1)
            self.assertFalse(r["gate_ok"])
            self.assertEqual(proj.translations()[uid]["dst"], "金币")
            (work / "overrides.json").write_text(json.dumps({
                uid: {},
                "fedcba9876543210": "孤立译文",
            }, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(proj.validate()["reject"], 1)
            self.assertEqual(proj.translations()[uid]["dst"], "金币")
        finally:
            tmp.cleanup()

    def test_invalid_override_blocks_build(self):
        tmp, work, proj, uid = self._one_unit("Gold: {0}", "金币")
        try:
            self._override(work, uid, "金币")
            with self.assertRaises(SystemExit) as cm:
                proj.build()
            self.assertIn("1 条记录被拒绝回写", str(cm.exception))
            self._override(work, uid, "金币：{0}")
            zip_path = proj.build()
            import zipfile
            with zipfile.ZipFile(zip_path) as z:
                self.assertIn("金币：{0}", z.read("data/s.txt").decode("utf-8"))
        finally:
            tmp.cleanup()

    def test_override_only_touches_its_own_uid(self):
        """同文多处出现时，人工覆盖只作用于被改的那一条。"""
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "a.txt").write_text("Save Game\n", encoding="utf-8")
            (game / "data" / "b.txt").write_text("Save Game\n", encoding="utf-8")
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator())
            uids = {r["file"]: r["uid"] for r in proj.translations().values()}
            self.assertEqual(len(uids), 2, uids)
            self._override(work, uids["data/a.txt"], "保存游戏")
            recs = proj.translations()
            self.assertEqual(recs[uids["data/a.txt"]]["dst"], "保存游戏")
            self.assertEqual(recs[uids["data/b.txt"]]["dst"], "译:Save Game")
            self.assertEqual(recs[uids["data/a.txt"]]["engine"], "manual")
            self.assertEqual(recs[uids["data/b.txt"]]["engine"], "model")
            self.assertEqual(proj.validate()["reject"], 0)
        finally:
            tmp.cleanup()

    def test_override_gates_against_record_when_units_missing(self):
        """units.jsonl 被删（例如只拿到别人的 work 目录）时仍按记录里的原文守门。"""
        tmp, work, proj, uid = self._one_unit("Gold: {0}", "金币：{0}")
        try:
            (work / "units.jsonl").unlink()
            self._override(work, uid, "金币")
            rec = proj.translations()[uid]
            self.assertEqual(rec["severity"], "reject")
            self.assertTrue(any("缺失占位符" in i for i in rec["issues"]), rec["issues"])
        finally:
            tmp.cleanup()

    def test_ui_shows_reject_immediately_after_invalid_override(self):
        """界面上改完译文就该看到结论，而不是先显示「已改」再去点质检。"""
        from PySide6.QtWidgets import QApplication

        from app.ui_game import GamePage
        app = QApplication.instance() or QApplication([])
        tmp, work, proj, uid = self._one_unit("Gold: {0} <b>Hi</b>", "金币")
        try:
            page = GamePage()
            page.proj = proj
            page._fill_table()
            row = next(i for i, r in enumerate(page._rows) if r["uid"] == uid)
            self.assertEqual(page.table.item(row, 4).text(), "拒绝")

            page.table.item(row, 3).setText("金币：{0} <b>你好</b>")
            app.processEvents()
            self.assertEqual(page.table.item(row, 4).text(), "通过")
            self.assertEqual(page.table.item(row, 4).toolTip(), "无问题")

            page.table.item(row, 3).setText("金币：{0} 你好")
            app.processEvents()
            self.assertEqual(page.table.item(row, 4).text(), "拒绝")
            self.assertIn("缺失占位符", page.table.item(row, 4).toolTip())
            self.assertIn("拒绝", page.log_view.toPlainText())
        finally:
            tmp.cleanup()


class TestLongTextAndPerformance(unittest.TestCase):
    def test_long_text_guard_is_bounded(self):
        src = "The quick brown fox jumps over the lazy dog. " * 500
        dst = "敏捷的狐狸跳过懒惰的狗。" * 500
        t0 = time.perf_counter()
        v = check(src, dst)
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertIn(v.severity, ("ok", "review", "reject"))

    def test_long_unit_does_not_hang_pipeline(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "long.txt").write_text("Lore: " + "word " * 4000, encoding="utf-8")
            proj = Project(game, work)
            t0 = time.perf_counter()
            proj.extract()
            proj.translate(MarkTranslator())
            self.assertTrue(proj.validate()["gate_ok"])
            self.assertLess(time.perf_counter() - t0, 10.0)
        finally:
            tmp.cleanup()


class TestGamePageUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _wait(self, page, timeout=8.0):
        end = time.time() + timeout
        while time.time() < end:
            self.app.processEvents()
            w = page.worker
            if w is None or not w.isRunning():
                break
            time.sleep(0.01)
        self.app.processEvents()

    def test_full_ui_chain_and_override_display(self):
        from app.ui_game import GamePage
        tmp, game, work = scenario()
        try:
            page = GamePage()
            page.game_edit.setText(str(game))
            page.work_edit.setText(str(work))
            self.assertIsNotNone(page.dst_combo, "界面缺少目标语言选择")

            page.on_extract()
            self._wait(page)
            self.assertIn("抽取完成", page.log_view.toPlainText())
            self.assertGreater(len(page.proj.extract()), 0)

            page.backend.setCurrentIndex(0)
            page.dst_combo.setCurrentIndex(page.dst_combo.findData("zh"))
            page.on_translate()
            self._wait(page)
            page.on_validate()
            self._wait(page)
            self.assertGreater(page.table.rowCount(), 0)
            self.assertIn("条", page.table_info.text())

            # 双击改译文：写 overrides，且不弹窗、不卡线程
            item = page.table.item(0, 3)
            item.setText("界面手改")
            self.assertTrue((work / "overrides.json").exists())
            self.assertIn("界面手改", (work / "overrides.json").read_text(encoding="utf-8"))

            page.on_build()
            self._wait(page)
            self.assertTrue(list(work.glob("patch-*.zip")))
        finally:
            tmp.cleanup()

    def test_ui_language_switch_reaches_translator(self):
        from app.ui_game import GamePage
        tmp, game, work = scenario()
        try:
            page = GamePage()
            page.game_edit.setText(str(game))
            page.work_edit.setText(str(work))
            page.on_extract()
            self._wait(page)
            page.src_combo.setCurrentIndex(page.src_combo.findData("ja"))
            page.dst_combo.setCurrentIndex(page.dst_combo.findData("ru"))
            page.backend.setCurrentIndex(0)
            page.on_translate()
            self._wait(page)
            self.assertIn("ja→ru", page.log_view.toPlainText())
            meta = json.loads((work / "project.json").read_text(encoding="utf-8"))
            self.assertEqual((meta["source"], meta["target"]), ("ja", "ru"))
        finally:
            tmp.cleanup()

    def test_table_fill_with_many_rows_is_bounded(self):
        from app.ui_game import GamePage
        tmp, game, work = scenario()
        try:
            proj = Project(game, work)
            proj.extract()
            proj.translate(MarkTranslator())
            import json as _json
            base = list(proj.translations().values())
            many = [base[i % len(base)] for i in range(2100)]
            with open(work / "translations.jsonl", "w", encoding="utf-8") as f:
                for i, r in enumerate(many):
                    r = dict(r, uid=f"{i:016x}")
                    f.write(_json.dumps(r, ensure_ascii=False) + "\n")
            page = GamePage()
            page.proj = proj
            t0 = time.perf_counter()
            page._fill_table()
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 5.0, f"表格填充耗时 {elapsed:.2f}s")
            self.assertEqual(page.table.rowCount(), 2000)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
