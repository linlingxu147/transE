"""查词模块（词典层）回归：不依赖模型/网络，只要求 ecdict.db 存在。

词典本体是外部数据（86MB），没装就 skip，不让打包/CI 挂掉。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.lexicon import Lexicon, _is_stub, _pretty_phonetic, _split_senses  # noqa: E402
from app.learning import save_meaning  # noqa: E402
from app.peek import clamp_range, union_rect, Membrane  # noqa: E402
from app.sense import pick_gloss, parse_index, split_glosses  # noqa: E402

LEX = Lexicon()


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestLexicon(unittest.TestCase):
    def test_exact_word(self):
        e = LEX.lookup("perceive")
        self.assertIsNotNone(e)
        self.assertEqual(e["word"], "perceive")
        self.assertTrue(e["senses"])
        # 以前写成 assertIn("感知", e["senses"][0] + e["senses"][-1] + "感知")：
        # 把要找的词又拼回被搜索的串里，断言永远为真。实测库里 perceive 的
        # 释义是"vt. 感觉, 认知, 理解, 意识到"，所以只断言"有中文释义"，
        # 不把具体译法焊死在测试里
        self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in e["senses"][0]),
                        f"释义应该是中文：{e['senses']}")
        self.assertTrue(e["phonetic"])

    def test_inflection_to_lemma(self):
        went = LEX.lookup("went")
        self.assertEqual(went["word"], "go")
        self.assertEqual(went["found_form"], "过去式")
        books = LEX.lookup("books")
        self.assertEqual(books["word"], "book")
        self.assertEqual(books["found_form"], "复数")

    def test_real_entry_keeps_own_card(self):
        e = LEX.lookup("running")
        self.assertEqual(e["word"], "running")
        self.assertIn("run", e["lemma_note"])

    def test_phrase(self):
        e = LEX.lookup("take into account")
        self.assertIsNotNone(e)
        self.assertEqual(e["word"], "take into account")

    def test_unknown_returns_none(self):
        self.assertIsNone(LEX.lookup("blorptastic zzz"))

    def test_suggest_is_frequency_ordered(self):
        got = LEX.suggest("per", 6)
        self.assertIn("person", got)
        self.assertTrue(all(w.lower().startswith("per") for w in got))

    def test_typo_correct(self):
        self.assertIn("receive", LEX.correct("recieve"))

    def test_stats(self):
        s = LEX.stats()
        self.assertGreater(s["words"], 500000)


@unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
class TestCorrection(unittest.TestCase):
    """拼写纠错：首字母写错也要能召回，常见词不能被字母序挤掉。

    旧实现只取前两个字符做前缀、取 80 个候选、按 (距离, 词长, 字母序) 排，
    实测 teh→the 查不到（te 前缀圈不到 the）、wierd→weird 查不到（w 前缀的
    前 80 高频词里没有 weird）。
    """

    def test_first_letter_typo(self):
        self.assertEqual(LEX.correct("teh")[0], "the")

    def test_low_frequency_target_kept(self):
        self.assertIn("weird", LEX.correct("wierd"))

    def test_common_transposition(self):
        self.assertEqual(LEX.correct("beleive")[0], "believe")
        self.assertEqual(LEX.correct("freind")[0], "friend")
        self.assertEqual(LEX.correct("tomorow")[0], "tomorrow")

    def test_long_word(self):
        self.assertEqual(LEX.correct("accomodation")[0], "accommodation")

    def test_garbage_has_no_candidates(self):
        self.assertEqual(LEX.correct("qxzvbn"), [])

    def test_non_ascii_rejected(self):
        self.assertEqual(LEX.correct("银行"), [])


class TestBrokenLexicon(unittest.TestCase):
    """词典文件损坏时查询必须降级，不能把 sqlite 异常抛到 GUI 线程。

    查词页每按一个键都会调 suggest，旧实现在 90MB 库被占用/拷坏时
    直接抛 DatabaseError。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ecdict.db"
        self.path.write_bytes(b"not a sqlite database" * 8)
        self.lx = Lexicon(self.path)

    def tearDown(self):
        self.lx.close()
        self.tmp.cleanup()

    def test_available_is_only_a_file_check(self):
        self.assertTrue(self.lx.available())

    def test_queries_degrade_to_empty(self):
        self.assertIsNone(self.lx.lookup("hello"))
        self.assertEqual(self.lx.suggest("he"), [])
        self.assertEqual(self.lx.correct("teh"), [])
        self.assertEqual(self.lx.stats(), {"words": 0, "forms": 0})



class TestHelpers(unittest.TestCase):
    def test_stub_detect(self):
        self.assertTrue(_is_stub("go的过去式"))
        self.assertFalse(_is_stub("vt. 感觉, 认知, 理解, 意识到"))

    def test_phonetic_normalize(self):
        self.assertEqual(_pretty_phonetic("pә'si:v"), "pəˈsiːv")


class TestDomainSenses(unittest.TestCase):
    """领域标签行：[网络] 留 extra，其余（计/经/医…）剥标签后进义项。

    原来整行都丢进 extra，`online`/`internet`/`remaining` 这类只有领域义的词
    就只剩英文 definition；`strip("[]")` 还会把 `[计] 联机` 弄成 `计] 联机`。
    """

    def test_domain_line_becomes_sense(self):
        senses, extra = _split_senses("[计] 联机")
        self.assertEqual(senses, ["联机"])
        self.assertEqual(extra, [])

    def test_stacked_tags(self):
        senses, extra = _split_senses("[计][化] 联机")
        self.assertEqual(senses, ["联机"])
        self.assertEqual(extra, [])

    def test_network_tag_stays_extra(self):
        senses, extra = _split_senses("n. 罩, 风帽\\nv. 覆盖\\n[网络] 胡德")
        self.assertEqual(senses, ["n. 罩, 风帽", "v. 覆盖"])
        self.assertEqual(extra, ["胡德"])

    def test_no_bracket_leftover(self):
        senses, _ = _split_senses("[经] 债务转期")
        self.assertEqual(senses, ["债务转期"])
        self.assertNotIn("[", "".join(senses))
        self.assertNotIn("]", "".join(senses))


class TestSaveMeaning(unittest.TestCase):
    """生词本释义的回退链：中文义项 → 领域义 → 英文定义，不能为空。"""

    def test_prefers_senses(self):
        self.assertEqual(save_meaning({"senses": ["vt. 感觉", "n. 知觉"]}),
                         "vt. 感觉；n. 知觉")

    def test_falls_back_to_domain_senses(self):
        self.assertEqual(save_meaning({"senses": [], "extra": ["联机"]}), "联机")

    def test_falls_back_to_definition(self):
        self.assertEqual(save_meaning({"senses": [], "extra": [],
                                       "definition": ["a. 联机的"]}), "a. 联机的")

    def test_empty_entry(self):
        self.assertEqual(save_meaning({}), "")

    def test_caps_length(self):
        self.assertLessEqual(len(save_meaning({"senses": ["x" * 400]})), 200)

    @unittest.skipUnless(LEX.available(), "未生成 data/dict/ecdict.db")
    def test_real_domain_only_word(self):
        # online 的 translation 整行是 "[计] 联机"，现在应作为正经义项显示
        e = LEX.lookup("online")
        self.assertEqual(e["senses"], ["联机"])
        meaning = save_meaning(e)
        self.assertEqual(meaning, "联机")
        self.assertNotIn("[", meaning)
        self.assertNotIn("]", meaning)


class TestVocabExport(unittest.TestCase):
    """生词本条目缺 meaning（旧文件/手改）时导出不能崩。"""

    def test_missing_meaning_does_not_crash(self):
        from app.learning import VocabBook
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "vocab.json"
            p.write_text(json.dumps([{"word": "ad hoc"},
                                     {"word": "budget", "meaning": "预算"}],
                                    ensure_ascii=False), "utf-8")
            book = VocabBook(p)
            out = book.export_md(Path(d) / "out.md")
            text = out.read_text("utf-8")
            self.assertIn("（待补释义）", text)
            self.assertIn("预算", text)




class TestDragSelect(unittest.TestCase):
    """滑译取词：锚点→目标收敛成同行连续区间，超长只保留靠锚点的一侧。"""

    def test_forward(self):
        self.assertEqual(clamp_range(2, 4, 10), (2, 4))

    def test_backward(self):
        self.assertEqual(clamp_range(4, 2, 10), (2, 4))

    def test_same_word(self):
        self.assertEqual(clamp_range(3, 3, 10), (3, 3))

    def test_cap_forward(self):
        self.assertEqual(clamp_range(1, 9, 20), (1, 6))   # 6 个词上限

    def test_cap_backward(self):
        self.assertEqual(clamp_range(9, 1, 20), (4, 9))

    def test_cap_at_line_end(self):
        self.assertEqual(clamp_range(13, 19, 20), (13, 18))

    def test_empty(self):
        self.assertEqual(clamp_range(0, 0, 0), (0, -1))

    def test_union_rect(self):
        self.assertEqual(union_rect([(10, 20, 30, 10), (50, 18, 20, 12)]),
                         (10, 18, 60, 12))

    def test_bare_strips_punctuation(self):
        self.assertEqual(Membrane._bare("Account,"), "account")
        self.assertEqual(Membrane._bare("“hello”"), "hello")


class TestSenseRank(unittest.TestCase):
    """按本行译文给义项排序：命中要准，分不清就闭嘴。"""

    BANK = ["n. 银行", "n. 堤", "n. 岸"]
    CHARGE = ["n. 指控", "n. 费用", "n. 冲锋", "n. 电荷", "n. 炸药",
              "vt. 控诉", "vt. 使充电"]
    ISSUE = ["n. 发行", "n. 问题", "n. 后果"]
    APP = ["n. 应用", "n. 申请", "n. 志愿书", "n. 应用程序"]

    def test_split_glosses_keeps_pos(self):
        self.assertEqual(split_glosses(["n. 银行, 堤, 岸"]),
                         ["n. 银行", "n. 堤", "n. 岸"])
        self.assertEqual(split_glosses(["vt. 感觉, 认知"]),
                         ["vt. 感觉", "vt. 认知"])

    def test_bank_river(self):
        idx, _ = pick_gloss(self.BANK, "他坐在河岸边。")
        self.assertEqual(idx, 2)

    def test_bank_downtown(self):
        idx, _ = pick_gloss(self.BANK, "她在市中心的一家银行工作。")
        self.assertEqual(idx, 0)

    def test_charge_phone(self):
        idx, _ = pick_gloss(self.CHARGE, "我们出发前需要给手机充电。")
        self.assertEqual(self.CHARGE[idx], "vt. 使充电")

    def test_charged_with_theft(self):
        idx, _ = pick_gloss(self.CHARGE, "昨晚他被指控盗窃。")
        self.assertEqual(self.CHARGE[idx], "n. 指控")

    def test_issue_problem(self):
        idx, _ = pick_gloss(self.ISSUE, "这是一个我们必须解决的严重问题。")
        self.assertEqual(self.ISSUE[idx], "n. 问题")

    def test_application_form(self):
        idx, _ = pick_gloss(self.APP, "请在周五之前提交你的申请。")
        self.assertEqual(self.APP[idx], "n. 申请")

    def test_application_program_prefers_longer(self):
        idx, _ = pick_gloss(self.APP, "这个应用程序运行在 Windows 上。")
        self.assertEqual(self.APP[idx], "n. 应用程序")

    def test_ambiguous_tie_gives_up(self):
        idx, why = pick_gloss(["n. 甲", "n. 乙"], "甲乙双方")
        self.assertEqual(idx, -1)
        self.assertTrue(why)

    def test_no_overlap_gives_up(self):
        idx, _ = pick_gloss(self.BANK, "今天的天气不错。")
        self.assertEqual(idx, -1)

    def test_single_char_stopword_rejected(self):
        idx, _ = pick_gloss(["n. 的", "n. 了"], "他的书")
        self.assertEqual(idx, -1)

    def test_parse_index(self):
        self.assertEqual(parse_index("2", 5), 1)
        self.assertEqual(parse_index("答案：3", 5), 2)
        self.assertEqual(parse_index("0", 5), -1)
        self.assertEqual(parse_index("9", 5), -1)
        self.assertEqual(parse_index("不知道", 5), -1)


if __name__ == "__main__":
    unittest.main()
