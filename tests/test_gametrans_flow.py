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
                # 标签内文字是第二遍单独翻的，假翻译器也会给它加前缀，
                # 所以比对前把前缀去掉——这条测的是特殊字符有没有活下来。
                self.assertIn(a.replace("\n", ""), b.replace("\n", "").replace("译:", ""))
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


class TestLocalBackendPrompt(unittest.TestCase):
    """本地后端的 system 必须是"实测最优"那一版，不是照抄模型卡。

    三方实测（1.8B-Q4，12 条游戏文本）：
      A 实时链路 system（"Output exactly one line per input line…"）→ 能用，
        但 `fast travel` 译成"快速移动"、`Boss` 掉大小写；
      B 自造本地化 system + 术语块                                       → 最好
      C 官方单条模板放 user 侧 → 模型把指令照抄回来（12 行输出全是提示词），3.3s
      E 官方措辞放 system      → `Back` 直接不翻
    所以 B 的四个要素（角色 / 占位符 / 空格 / 逐行）少一个都可能退化。
    """

    def test_system_keeps_the_four_measured_requirements(self):
        from tools.gametrans.translator import _local_system_prompt
        p = _local_system_prompt("en", "zh")
        self.assertIn("游戏本地化", p)                  # 角色，去掉会被当续写
        self.assertIn("占位符", p)                      # 回写格式
        self.assertIn("不要在中英文或数字之间插入多余空格", p)
        self.assertIn("输入几行就输出几行", p)           # 位置对齐

    def test_system_uses_full_language_name(self):
        from tools.gametrans.translator import _local_system_prompt
        self.assertIn("译成英文", _local_system_prompt("zh", "en"))
        self.assertIn("译成日文", _local_system_prompt("en", "ja"))

    def test_glossary_uses_official_terminology_wording(self):
        from tools.gametrans.translator import _local_system_prompt
        p = _local_system_prompt("en", "zh", {"Aggro": "仇恨值", "Rune": "符文"})
        self.assertIn("参考下面的翻译", p)
        self.assertIn("Aggro 翻译成 仇恨值", p)
        self.assertIn("Rune 翻译成 符文", p)

    def test_glossary_block_absent_when_empty(self):
        from tools.gametrans.translator import _local_system_prompt
        self.assertNotIn("参考下面的翻译", _local_system_prompt("en", "zh"))

    def test_local_backend_passes_system_prompt_to_gguf_engine(self):
        from tools.gametrans.translator import LocalTranslator
        spec = mock.Mock(id="hymt3-1.8b-q4", runtime="llama_server",
                         installed=True, name="Hy-MT3 1.8B")
        engine = mock.Mock()
        engine.translate.return_value = ["译文"]
        with mock.patch("app.models.by_id", return_value=spec), \
             mock.patch("app.models.installed_nmt", return_value=[]), \
             mock.patch("app.models.load_local", return_value=engine) as load:
            tr = LocalTranslator("hymt3-1.8b-q4")
        self.assertIn("system_prompt", load.call_args.kwargs)
        self.assertIn("游戏本地化", load.call_args.kwargs["system_prompt"])
        self.assertEqual(tr.translate_batch(["Start Game"]), ["译文"])

    def test_glossary_reaches_the_engine_prompt(self):
        """词表后置塞进来（抽词之后才有内容），要能触发提示词重拼。"""
        from tools.gametrans.translator import LocalTranslator
        spec = mock.Mock(id="hymt3-1.8b-q4", runtime="llama_server",
                         installed=True, name="Hy-MT3 1.8B")
        engine = mock.Mock()
        engine.translate.return_value = ["译文"]
        engine.system_prompt = ""
        with mock.patch("app.models.by_id", return_value=spec), \
             mock.patch("app.models.installed_nmt", return_value=[]), \
             mock.patch("app.models.load_local", return_value=engine):
            tr = LocalTranslator("hymt3-1.8b-q4")
            tr.glossary = {"Aggro": "仇恨值"}
            tr.translate_batch(["Aggro reset"])
        self.assertIn("Aggro 翻译成 仇恨值", engine.system_prompt)

    def test_onnx_backend_never_gets_a_prompt(self):
        """OPUS-MT 这类 NMT 没有 prompt 概念，硬传会直接抛错。"""
        from tools.gametrans.translator import LocalTranslator
        spec = mock.Mock(id="opus-mt-en-zh-int8", runtime="marian_onnx",
                         installed=True, name="OPUS-MT")
        engine = mock.Mock()
        engine.translate.return_value = ["译文"]
        with mock.patch("app.models.by_id", return_value=spec), \
             mock.patch("app.models.installed_nmt", return_value=[]), \
             mock.patch("app.models.load_local", return_value=engine) as load:
            tr = LocalTranslator("opus-mt-en-zh-int8")
        self.assertEqual(load.call_args.kwargs, {})
        tr.translate_batch(["Start Game"], source="en")
        self.assertFalse(isinstance(getattr(engine, "system_prompt", None), str)
                         and "游戏" in engine.system_prompt)


class _FakeModel:
    """假模型：保留 {{tN}}、只替换映射里的词，模拟"正确的模型行为"。"""

    name = "fake"
    batch_size = 8

    def __init__(self, mapping=None, fixed=None):
        self.calls: list[tuple[list[str], str, str]] = []
        self.mapping = mapping or {}
        self.fixed = fixed

    def translate_batch(self, texts, target="zh", source="en"):
        self.calls.append((list(texts), target, source))
        if self.fixed is not None:
            return [self.fixed for _ in texts]
        out = []
        for t in texts:
            for k, v in self.mapping.items():
                t = t.replace(k, v)
            out.append(t)
        return out

    def describe(self):
        return "fake"


class TestRichTextMasking(unittest.TestCase):
    """富文本标签靠遮罩进出，不靠提示词。

    实测让模型直接看标签，1.8B 会把 `<color=#ff0000>Burns</color>` 改写成
    `{Burns}`（回写即毁文本），或者标签保住但里面的单词不翻。
    """

    def test_round_trip_keeps_tags_and_order(self):
        from tools.gametrans.markup import mask_spans, unmask_spans
        for src in ("<color=#ff0000>Burns</color> all enemies",
                    "Press <b>[E]</b> to open the <i>Journal</i>",
                    "[b]Fire Scroll[/b] - deals {0} damage",
                    "<br/><#FF0000>Danger</>", '<a href="x">link</a>',
                    "<b><i>Nested</i></b> x"):
            masked, spans = mask_spans(src)
            self.assertNotIn("<", masked.replace("{{", ""), masked)
            self.assertEqual(unmask_spans(masked, spans), src, src)

    def test_prose_angle_brackets_are_not_tags(self):
        from tools.gametrans.markup import mask_spans
        for src in ("a < b and 3 < 5", "if x<y and y>z", "no tags here"):
            self.assertEqual(mask_spans(src), (src, []), src)

    def test_unmask_rejects_broken_output(self):
        from tools.gametrans.markup import unmask_spans
        spans = [("tag", "<b>"), ("inner", "Hi"), ("tag", "</b>")]
        self.assertIsNone(unmask_spans("只说了一个 {{s0}}", spans))
        self.assertIsNone(unmask_spans("{{s0}}{{s1}}{{s2}}x{{s9}}", spans))

    def test_inner_text_is_separated_and_symbols_skipped(self):
        from tools.gametrans.markup import inner_texts, mask_spans
        _m, spans = mask_spans("Press <b>[E]</b> to open the <i>Journal</i>")
        self.assertEqual(inner_texts(spans), ["Journal"])

    def test_translator_sees_placeholders_not_tags(self):
        """送进模型的是 {{tN}}，还原后标签逐个归位。"""
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "s.txt").write_text(
                "<color=#ff0000>Burns</color> all enemies\n", encoding="utf-8")
            proj = Project(game, work)
            proj.extract()
            tr = _FakeModel({"Burns": "灼烧"})
            proj.translate(tr)
            payload = tr.calls[0][0]
            self.assertTrue(any("{{s0}}" in p for p in payload), payload)
            self.assertFalse(any("<color" in p for p in payload), payload)
            dst = next(iter(proj.translations().values()))["dst"]
            # 标签位置由槽位保证，内文走第二遍单独翻
            self.assertEqual(dst, "<color=#ff0000>灼烧</color> all enemies")
        finally:
            tmp.cleanup()

    def test_tag_inner_left_untranslated_is_reviewed(self):
        from tools.gametrans.guard import check
        v = check("<color=#ff0000>Burns</color> all enemies for {0} damage.",
                  "<color=#ff0000>Burns</color>所有敌人，造成{0}伤害。", target="zh")
        self.assertEqual(v.severity, "review")
        self.assertTrue(any("标签内文字未翻译" in i for i in v.issues), v.issues)
        ok = check("<color=#ff0000>Burns</color> all enemies.",
                   "<color=#ff0000>灼烧</color>所有敌人。", target="zh")
        self.assertEqual(ok.severity, "ok")

    def test_lost_tags_fall_through_to_reject(self):
        """模型把标签整段丢掉时，别退回原文把问题藏起来，必须报 reject。"""
        from tools.gametrans.project import Project as P
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "s.txt").write_text(
                "Gold: {0} <b>Hi</b>\n", encoding="utf-8")
            proj = P(game, work)
            proj.extract()
            proj.translate(_FakeModel(fixed="金币"))   # 标签整段消失
            uid = next(iter(proj.translations()))
            self.assertEqual(proj.translations()[uid]["severity"], "reject")
        finally:
            tmp.cleanup()


class _CtxModel:
    """记录每次调用时的上下文，返回带前缀的译文。"""

    name = "ctx"
    batch_size = 8

    def __init__(self):
        self.calls: list[list[str]] = []
        self.contexts: list[str] = []
        self.current = ""

    def set_context(self, context: str = ""):
        self.current = context or ""
        self.contexts.append(self.current)

    def set_siblings(self, siblings: list[str]):
        self.siblings = list(siblings or [])

    def translate_batch(self, texts, target="zh", source="en"):
        self.calls.append(list(texts))
        # 把当前上下文写进译文，才能验证"两条各自成条"而不是被合并
        return [f"{self.current}|{t}" for t in texts]

    def describe(self):
        return "ctx"


class TestContextHints(unittest.TestCase):
    """同一个词在不同文件位置要译成不同意思。

    实测：只给 `settings/video` 这种两层路径，7B 仍把角色的 back 译成"返回"；
    带上文件名和完整 key 之后才分出"返回/背部"、"火焰/开火"。
    """

    def test_same_source_different_location_is_translated_separately(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "ui.json").write_text(
                json.dumps({"settings": {"video": {"back": "Back"}}}), encoding="utf-8")
            (game / "data" / "character.json").write_text(
                json.dumps({"body": {"parts": {"back": "Back"}}}), encoding="utf-8")
            proj = Project(game, work)
            proj.extract()
            tr = _CtxModel()
            proj.translate(tr)
            # 同一句 "Back" 出现两次 → 必须走两条独立请求，各带各的位置
            self.assertEqual(len(tr.calls), 2, tr.calls)
            self.assertEqual([len(c) for c in tr.calls], [1, 1])
            joined = " ".join(tr.contexts)
            self.assertIn("character", joined)
            self.assertIn("ui_settings" if "ui_settings" in joined else "ui", joined)
            dsts = {r["dst"] for r in proj.translations().values()}
            self.assertEqual(len(dsts), 2, dsts)     # 两条各有自己的译文
        finally:
            tmp.cleanup()

    def test_line_number_path_falls_back_to_file_name(self):
        from types import SimpleNamespace
        tmp, game, work = scenario(seed=False)
        try:
            proj = Project(game, work)
            u = SimpleNamespace(file="data/strings.txt", path="line 7", context="line 7")
            self.assertEqual(proj._context_hint(u), "data/strings.txt")
        finally:
            tmp.cleanup()

    def test_context_reaches_the_engine_prompt(self):
        from tools.gametrans.translator import LocalTranslator
        spec = mock.Mock(id="hymt3-7b-q4", runtime="llama_server",
                         installed=True, name="Hy-MT3 7B")
        engine = mock.Mock()
        engine.translate.return_value = ["译文"]
        engine.system_prompt = ""
        with mock.patch("app.models.by_id", return_value=spec), \
             mock.patch("app.models.installed_nmt", return_value=[]), \
             mock.patch("app.models.load_local", return_value=engine):
            tr = LocalTranslator("hymt3-7b-q4")
        tr.set_context("data/character.json character.body.parts.back")
        tr.translate_batch(["Back"], target="zh", source="en")
        self.assertIn("data/character.json", engine.system_prompt)
        self.assertIn("游戏文件位置", engine.system_prompt)


class TestConsistency(unittest.TestCase):
    """译文一致性：同文不同译 + 术语未落实。

    按 (原文, 位置) 分开翻译之后，同一个词在不同位置得到不同译法可能是对的
    （返回/背部），所以只报给人看、不判错；真正判错的是"术语表给了译名却没用"。
    """

    def _units(self):
        from types import SimpleNamespace as NS
        return {
            "a": NS(file="ui.json", path="settings.back", context="settings"),
            "b": NS(file="char.json", path="body.back", context="body"),
            "c": NS(file="ui.json", path="settings.back2", context="settings"),
        }

    def test_same_source_different_dst_is_reported(self):
        from tools.gametrans.project import consistency_report
        recs = {"a": {"src": "Back", "dst": "返回"},
                "b": {"src": "Back", "dst": "背部"},
                "c": {"src": "Back", "dst": "返回"}}
        r = consistency_report(recs, self._units(), {})
        self.assertEqual(len(r["variants"]), 1)
        self.assertEqual({i["dst"] for i in r["variants"][0]["items"]},
                         {"返回", "背部"})

    def test_punctuation_only_difference_is_not_a_variant(self):
        from tools.gametrans.project import consistency_report
        recs = {"a": {"src": "Back", "dst": "返回"},
                "c": {"src": "Back", "dst": " 返回。"}}
        self.assertEqual(consistency_report(recs, self._units(), {})["variants"], [])

    def test_glossary_drift_detected_and_not_when_applied(self):
        from tools.gametrans.project import consistency_report
        bad = {"c": {"src": "Fire damage", "dst": "伤害"}}
        self.assertEqual(len(consistency_report(bad, self._units(), {"Fire": "火焰"})["drift"]), 1)
        good = {"c": {"src": "Fire damage", "dst": "火焰伤害"}}
        self.assertEqual(consistency_report(good, self._units(), {"Fire": "火焰"})["drift"], [])

    def test_term_boundary_prevents_false_positive(self):
        from tools.gametrans.project import consistency_report
        # Firefly 里含 Fire，但不是那个术语
        recs = {"c": {"src": "Firefly", "dst": "萤火虫"}}
        self.assertEqual(consistency_report(recs, self._units(), {"Fire": "火焰"})["drift"], [])

    def test_report_exposes_consistency_counts(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "ui.json").write_text(
                json.dumps({"settings": {"back": "Back", "fire": "Fire"}}),
                encoding="utf-8")
            (game / "data" / "char.json").write_text(
                json.dumps({"body": {"back": "Back"}}), encoding="utf-8")
            proj = Project(game, work)
            proj.extract()
            proj.translate(_FakeModel({"Back": "返回", "Fire": "火"}))
            r = proj.validate()
            self.assertIn("same_source_variants", r)
            self.assertIn("glossary_drift", r)
        finally:
            tmp.cleanup()


class TestSiblingHints(unittest.TestCase):
    """同组短文本进 prompt，给多义词消歧。

    实测：`Fire` 与 Water/Earth/Ice 同组 → "火"，与 Fire rate/Reload/Ammo
    同组 → "射击"；`Back` 与 Chest/Helmet/Gloves 同组 → "背部"。
    """

    def test_siblings_reach_the_engine_prompt(self):
        from tools.gametrans.translator import LocalTranslator
        spec = mock.Mock(id="hymt3-7b-q4", runtime="llama_server",
                         installed=True, name="Hy-MT3 7B")
        engine = mock.Mock()
        engine.translate.return_value = ["译文"]
        engine.system_prompt = ""
        with mock.patch("app.models.by_id", return_value=spec), \
             mock.patch("app.models.installed_nmt", return_value=[]), \
             mock.patch("app.models.load_local", return_value=engine):
            tr = LocalTranslator("hymt3-7b-q4")
        tr.set_siblings(["Water", "Earth", "Ice"])
        tr.translate_batch(["Fire"], target="zh", source="en")
        self.assertIn("【同组其他文本】Water、Earth、Ice", engine.system_prompt)

    def test_siblings_cap_at_24(self):
        from tools.gametrans.translator import LocalTranslator
        spec = mock.Mock(id="hymt3-7b-q4", runtime="llama_server",
                         installed=True, name="Hy-MT3 7B")
        with mock.patch("app.models.by_id", return_value=spec), \
             mock.patch("app.models.installed_nmt", return_value=[]), \
             mock.patch("app.models.load_local", return_value=mock.Mock()):
            tr = LocalTranslator("hymt3-7b-q4")
        tr.set_siblings([f"item{i}" for i in range(40)])
        self.assertEqual(len(tr.siblings), 24)

    def test_project_passes_file_siblings(self):
        tmp, game, work = scenario(seed=False)
        try:
            (game / "data").mkdir(parents=True)
            (game / "data" / "w.json").write_text(
                json.dumps({"fire": "Fire", "reload": "Reload", "ammo": "Ammo"}),
                encoding="utf-8")
            proj = Project(game, work)
            proj.extract()
            tr = _CtxModel()
            tr.siblings_seen = []
            orig = tr.set_siblings
            def spy(lst):
                orig(lst)
                tr.siblings_seen.append(list(lst))
            tr.set_siblings = spy
            proj.translate(tr)
            self.assertTrue(tr.siblings_seen)
            self.assertTrue(any("Reload" in s or "Ammo" in s
                                for s in tr.siblings_seen), tr.siblings_seen)
        finally:
            tmp.cleanup()


class TestTextureAdapter(unittest.TestCase):
    """文字画在贴图上的游戏：OCR 抽字 → 翻译 → 擦字重绘 → 再 OCR 验证。"""

    def setUp(self):
        # 默认把两个视觉模型都关掉，测的是适配器逻辑本身；单测再按需打开。
        self._p1 = mock.patch("tools.gametrans.adapters.texture._vlm_texts",
                              return_value=[])
        self._p2 = mock.patch("tools.gametrans.adapters.texture._qwen_boxes",
                              return_value=[])
        self._p1.start()
        self._p2.start()

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()

    def test_qwen_boxes_drive_units_and_paddle_texts_fill_labels(self):
        """Qwen 的框 + Paddle 的字：框全有，文字用更准的那份。"""
        from tools.gametrans.adapters.texture import TextureAdapter
        tmp, game, work = scenario(seed=False)
        try:
            src = game / "ui.png"
            self._image(src)
            boxes = [{"rect": [20, 20, 180, 30], "text": "SAVE GAME"},
                     {"rect": [20, 75, 200, 30], "text": "IRON SWORD"}]
            with mock.patch("tools.gametrans.adapters.texture._qwen_boxes",
                            return_value=boxes), \
                 mock.patch("tools.gametrans.adapters.texture._vlm_texts",
                            return_value=["SAVE GAME", "IRON SWORD"]):
                units, doc = TextureAdapter().extract(src, "ui.png")
            self.assertEqual([u.source for u in units], ["SAVE GAME", "IRON SWORD"])
            self.assertTrue(all(u.path.startswith("ocr[") for u in units))
            self.assertEqual(doc["manual_srcs"], [])
            self.assertEqual([b["rect"] for b in doc["blocks"]],
                             [[20, 20, 180, 30], [20, 75, 200, 30]])
        finally:
            tmp.cleanup()

    def _image(self, path: Path) -> None:
        from PIL import Image, ImageDraw, ImageFont
        path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (420, 140), (235, 235, 235))
        d = ImageDraw.Draw(img)
        f = ImageFont.truetype("arial.ttf", 30)
        d.text((20, 20), "SAVE GAME", font=f, fill=(25, 25, 25))
        d.text((20, 75), "IRON SWORD", font=f, fill=(25, 25, 25))
        img.save(path)

    def test_vlm_and_ocr_indices_never_collide(self):
        """VLM 条目下标和 OCR 块下标必须分开记，否则标题会被误删。

        实测踩过：OCR 只认出 2 块、VLM 认出 5 条，匹配集混用下标后
        VLM 的第 0 条（大标题）被当成"已匹配"丢掉了。
        """
        from unittest import mock
        from tools.gametrans.adapters.texture import TextureAdapter
        tmp, game, work = scenario(seed=False)
        try:
            src = game / "ui.png"
            self._image(src)
            vlm = ["EXTRA TITLE", "SAVE GAME", "IRON SWORD"]
            with mock.patch("tools.gametrans.adapters.texture._vlm_texts",
                            return_value=vlm):
                units, _doc = TextureAdapter().extract(src, "ui.png")
            srcs = [u.source for u in units]
            self.assertIn("EXTRA TITLE", srcs)
            self.assertIn("SAVE GAME", srcs)
            # 已匹配到框的不能再当无框条目重复出现
            self.assertNotIn("manual[1]", [u.path for u in units])
        finally:
            tmp.cleanup()

    def test_ring_std_flags_crossing_backgrounds(self):
        import numpy as np
        from tools.gametrans.adapters.texture import _ring_std
        flat = np.full((100, 100, 3), 200, np.uint8)
        boundary = flat.copy()
        boundary[:, :50] = 20
        self.assertLess(_ring_std(flat, 40, 40, 20, 20), 2)
        self.assertGreater(_ring_std(boundary, 40, 40, 20, 20), 50)

    def test_registered_for_image_extensions(self):
        from tools.gametrans.adapters import pick
        from tools.gametrans.adapters.texture import TextureAdapter
        for name in ("ui.png", "a.JPG", "b.webp"):
            self.assertIsInstance(pick(Path(name)), TextureAdapter, name)

    def test_extract_gives_boxes_and_length_limits(self):
        from tools.gametrans.adapters.texture import TextureAdapter
        tmp, game, work = scenario(seed=False)
        try:
            src = game / "ui.png"
            self._image(src)
            units, doc = TextureAdapter().extract(src, "ui.png")
            self.assertEqual([u.source for u in units], ["SAVE GAME", "IRON SWORD"])
            self.assertTrue(all(u.path.startswith("ocr[") for u in units))
            self.assertTrue(all(0 < u.max_len < 20 for u in units))
            self.assertEqual(len(doc["blocks"]), 2)
        finally:
            tmp.cleanup()

    def test_repack_removes_source_text(self):
        import cv2
        from app.ocr import shared_engine
        from tools.gametrans.adapters.texture import TextureAdapter
        tmp, game, work = scenario(seed=False)
        try:
            src = game / "ui.png"
            self._image(src)
            ad = TextureAdapter()
            _units, doc = ad.extract(src, "ui.png")
            out = game / "out.png"
            n = ad.repack(doc, {"ocr[0]": "保存游戏", "ocr[1]": "铁剑"}, out)
            self.assertEqual(n, 2)
            got = [b.text for b in shared_engine().run(cv2.imread(str(out)))]
            self.assertTrue(any("保存游戏" in t for t in got), got)
            self.assertTrue(any("铁剑" in t for t in got), got)
            self.assertFalse(any("SAVE" in t or "IRON" in t for t in got), got)
        finally:
            tmp.cleanup()

    def test_full_pipeline_writes_texture_into_patch(self):
        """图片必须被默认抽取范围收进来，并作为补丁产出。"""
        import zipfile
        tmp, game, work = scenario(seed=False)
        try:
            self._image(game / "data" / "ui.png")
            proj = Project(game, work)
            units = proj.extract()
            self.assertEqual(len(units), 2)
            proj.translate(_FakeModel({"SAVE GAME": "保存游戏",
                                       "IRON SWORD": "铁剑"}))
            zip_path = proj.build()
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
            self.assertTrue(any(n.endswith("data/ui.png") for n in names), names)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)