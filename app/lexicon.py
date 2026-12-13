"""离线词典查询层（ECDICT sqlite）。

对外只暴露确定性查询：精确词条、词形还原（running→run）、前缀补全、拼写纠错。
不做"AI 猜测"——查不到就返回 None，由调用方决定是否退到模型翻译并明确标注。

数据来源：ECDICT（MIT），`tools/build_lexicon.py` 生成 `data/dict/ecdict.db`。
"""
from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path

from .log import get_logger

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "dict" / "ecdict.db"

# 拼写纠错候选池：首字母范围内按词频取前 N 个再算编辑距离。
# 只取"前 2 字符前缀"会漏掉首字母就写错的词（teh→the），只按字母序
# 截断又会把 the/weird 这类词挤出结果，所以这里放宽范围并按词频排序。
CORRECT_CANDIDATES = 2500

POS_ZH = {
    "n": "名词", "v": "动词", "adj": "形容词", "adv": "副词",
    "prep": "介词", "conj": "连词", "pron": "代词", "num": "数词",
    "art": "冠词", "int": "感叹词", "aux": "助动词", "abbr": "缩写",
    "vt": "及物动词", "vi": "不及物动词", "a": "形容词",
}

FORM_ZH = {
    "p": "过去式", "d": "过去分词", "i": "现在分词", "3": "第三人称单数",
    "r": "比较级", "t": "最高级", "s": "复数", "0": "原型", "1": "原型变体",
}

TAG_ZH = {
    "zk": "中考", "gk": "高考", "cet4": "四级", "cet6": "六级",
    "ky": "考研", "toefl": "托福", "ielts": "雅思", "gre": "GRE",
}


STUB_HINTS = ("的过去式", "的过去分词", "的现在分词", "的复数", "的比较级",
              "的最高级", "的第三人称", "的变形")

# ECDICT 的领域标签：[计] 联机 / [经] 债务转期 / 【网络】胡德。
# [网络] 是网络词典的低质释义（常是多义词串），只进 extra；
# 其余（医/计/法/化/经/机/电/建/俚/地名…）是正经领域义，剥掉标签后当义项。
_DOMAIN_RE = re.compile(r"^(?:[\[【][^\]】]{1,8}[\]】]\s*)+")
_TAG_RE = re.compile(r"[\[【]([^\]】]{1,8})[\]】]")
_WEB_TAGS = {"网络", "網絡", "网络释义", "網絡釋義", "英汉", "汉英"}



def _is_stub(translation: str) -> bool:
    """词形条目常常只是 'go的过去式' 这种占位释义：短且带变形提示。"""
    t = (translation or "").replace("\\n", " ").strip()
    return len(t) <= 40 and any(h in t for h in STUB_HINTS)


def _split_senses(translation: str) -> tuple[list[str], list[str]]:
    """把 'n. 罩；风帽\\nv. 覆盖\\n[网络] 胡德' 拆成 (词典义, 网络义)。

    ECDICT 的换行是字面量 `\\n`（两个字符），必须先还原再拆。
    领域行（[计]/[经]/[医]…）是正经释义，剥掉标签后并进 senses——不这么
    做，`[计] 联机`（online）这类词就只剩英文 definition，中文义全丢。
    `[网络]` 行质量参差，仍留 extra 只给生词本兜底。
    """
    senses, extra = [], []
    text = (translation or "").replace("\\n", "\n")
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("[") or s.startswith("【"):
            m = _DOMAIN_RE.match(s)
            if m is None:
                extra.append(s)          # 形如 "[" 但不闭合：保持原样
                continue
            tags = [t.strip() for t in _TAG_RE.findall(m.group(0))]
            body = s[m.end():].strip()
            if not body:
                continue
            if any(t in _WEB_TAGS for t in tags):
                extra.append(body)
            else:
                senses.append(body)
        else:
            senses.append(s)
    return senses, extra


def _parse_pos(raw: str) -> list[tuple[str, str]]:
    """'v:70/n:30' -> [('v','70'), ('n','30')]，保持原顺序。"""
    out = []
    for part in (raw or "").split("/"):
        if ":" not in part:
            continue
        k, _, v = part.partition(":")
        k = k.strip().lower()
        if k:
            out.append((k, v.strip()))
    return out


def _parse_exchange(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (raw or "").split("/"):
        if ":" not in part:
            continue
        k, _, v = part.partition(":")
        label = FORM_ZH.get(k.strip())
        if label and v.strip():
            out[label] = v.strip()
    return out


def _distance(a: str, b: str) -> int:
    """Damerau-Levenshtein（词长短，够用）。"""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    prev2, prev = None, list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if (prev2 is not None and i > 1 and j > 1
                    and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]):
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[lb]


def _pretty_phonetic(raw: str) -> str:
    """ECDICT 的音标混用了西里尔 ә 和半角冒号，转成标准 IPA 字符。"""
    s = (raw or "").strip()
    return s.replace("ә", "ə").replace(":", "ː").replace("'", "ˈ")


class Lexicon:
    """线程安全的只读查询器：连接懒建，查询加锁。"""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else DEFAULT_DB
        self._db: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._warned = False

    # ---- 生命周期 ----
    def available(self) -> bool:
        return self.path.exists()

    def _warn_once(self, exc: Exception) -> None:
        """库损坏/被占用只记一条：查词页每按一次键都会走到这里。"""
        if self._warned:
            return
        self._warned = True
        get_logger("lexicon").warning("词典库读取失败，查词降级为空：%s", exc,
                                      exc_info=True)

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                try:
                    self._db.close()
                except Exception:
                    pass
                self._db = None

    def _conn(self) -> sqlite3.Connection | None:
        if not self.available():
            return None
        if self._db is None:
            with self._lock:
                if self._db is None:
                    self._db = sqlite3.connect(str(self.path), check_same_thread=False)
                    self._db.row_factory = sqlite3.Row
                    self._db.execute("PRAGMA query_only=ON")
        return self._db

    # ---- 查询 ----
    def lookup(self, text: str) -> dict | None:
        """精确查词；失败时按词形表还原（went→go）。返回 None 表示词典没有。"""
        q = (text or "").strip().strip(".,:;!?()[]{}\"'“”‘’")
        if not q or len(q) > 64:
            return None
        try:
            db = self._conn()
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return None
        if db is None:
            return None
        q_low = q.lower()
        try:
            with self._lock:
                own = db.execute("SELECT * FROM words WHERE word = ?", (q,)).fetchone()
                hit_form = ""
                lemma_note = ""
                row = own
                if " " not in q:
                    f = db.execute("SELECT lemma, kind FROM forms WHERE form = ?",
                                   (q_low,)).fetchone()
                    if f is not None and f["lemma"].lower() != (
                            row["word"].lower() if row else q_low):
                        label = FORM_ZH.get(f["kind"] or "", "")
                        if row is None or _is_stub(row["translation"]):
                            # 自己只是"X 的过去式"这种占位，卡片改讲原形
                            base = db.execute("SELECT * FROM words WHERE word = ?",
                                              (f["lemma"],)).fetchone()
                            if base is not None:
                                row = base
                                hit_form = f["kind"] or ""
                        elif label:
                            # 自己有正经词条（如 running），卡片讲自己，但标注它是谁的变形
                            lemma_note = f"{f['lemma']} 的{label}"
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return None
        if row is None:
            return None
        senses, extra = _split_senses(row["translation"])
        own_senses: list[str] = []
        if own is not None and own["word"].lower() != row["word"].lower():
            own_senses, _ = _split_senses(own["translation"])
        return {
            "word": row["word"],
            "query": q,
            "phonetic": _pretty_phonetic(row["phonetic"]),
            "pos": _parse_pos(row["pos"]),
            "pos_text": row["pos"] or "",
            "senses": senses,
            "extra": extra,
            "definition": [s.strip() for s in (row["definition"] or "").replace("\\n", "\n").split("\n") if s.strip()],
            "collins": int(row["collins"] or 0),
            "oxford": bool(row["oxford"]),
            "tags": [TAG_ZH.get(t, t) for t in (row["tag"] or "").split()],
            "bnc": int(row["bnc"] or 0),
            "frq": int(row["frq"] or 0),
            "forms": _parse_exchange(row["exchange"]),
            "found_form": FORM_ZH.get(hit_form, ""),
            "lemma_note": lemma_note,
            "own_senses": own_senses,
        }

    def suggest(self, prefix: str, limit: int = 8) -> list[str]:
        """前缀补全：按词频（frq 越小越常见）排序，没词频的排后面。"""
        p = (prefix or "").strip().lower()
        if not p:
            return []
        try:
            db = self._conn()
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return []
        if db is None:
            return []
        lo, hi = p, p + "\uffff"
        try:
            with self._lock:
                rows = db.execute(
                    "SELECT word FROM words WHERE word >= ? AND word < ? AND length(word) <= 32 "
                    "ORDER BY CASE WHEN frq > 0 THEN frq ELSE 999999 END, length(word) LIMIT ?",
                    (lo, hi, limit)).fetchall()
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return []
        return [r["word"] for r in rows]

    def correct(self, word: str, limit: int = 3) -> list[str]:
        """拼写纠错：在同首字母、词长相近的高频词里算编辑距离，最多 2 次编辑。

        候选池按首字母放宽而不是取前两个字符：`teh` 的正确词是 `the`，
        前两字符 `te` 根本圈不到它。池内按词频排序，排名在前的常见词
        （the / weird）不会因为字母序被挤出结果。
        """
        w = (word or "").strip().lower()
        if len(w) < 3 or not w.isalpha():
            return []
        try:
            db = self._conn()
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return []
        if db is None:
            return []
        head = w[:1]
        lo_len, hi_len = max(1, len(w) - 2), len(w) + 2
        try:
            with self._lock:
                rows = db.execute(
                    "SELECT word, frq FROM words "
                    "WHERE word >= ? AND word < ? AND length(word) BETWEEN ? AND ? "
                    "ORDER BY CASE WHEN frq > 0 THEN frq ELSE 999999 END, length(word) "
                    "LIMIT ?",
                    (head, head + "\uffff", lo_len, hi_len,
                     CORRECT_CANDIDATES)).fetchall()
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return []
        scored: list[tuple[int, int, int, str]] = []
        for r in rows:
            c = r["word"]
            if not c.isalpha():
                continue
            d = _distance(w, c.lower())
            if 0 < d <= 2:
                frq = int(r["frq"] or 0) or 999999
                scored.append((d, frq, len(c), c))
        scored.sort()
        return [c for *_, c in scored[:limit]]


    def is_word(self, text: str) -> bool:
        t = (text or "").strip()
        return bool(t) and " " not in t and t.replace("'", "").replace("-", "").isalpha()

    def stats(self) -> dict:
        try:
            db = self._conn()
        except sqlite3.Error as exc:
            self._warn_once(exc)
            return {"words": 0, "forms": 0}
        if db is None:
            return {"words": 0, "forms": 0}
        with self._lock:
            try:
                n = db.execute("SELECT v FROM meta WHERE k='words'").fetchone()
                f = db.execute("SELECT v FROM meta WHERE k='forms'").fetchone()
                return {"words": int(n["v"]) if n else 0,
                        "forms": int(f["v"]) if f else 0}
            except Exception:
                return {"words": 0, "forms": 0}
