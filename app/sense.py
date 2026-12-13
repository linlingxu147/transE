"""按句语境给义项排序：先用本行译文当证据，译文没命中才退回本地小模型。

主路径不调模型：膜本来就把这一行译成了中文，译文里通常已经有该词在本句的意思
（"He sat on the bank of the river" → "他坐在河岸边"）。词典义项与整行译文做
最长公共子串匹配即可，零额外推理、零延迟（实测 bank/charge/issue/application
这组多义词 6/7 直接命中，且不会引入模型抖动）。

意译把词换了说法时（bank of the river → "河边"），匹配不到「岸」，这时才用
Qwen1.5B 选编号兜底；这条路径要起 1.5B 进程，所以只发生在少数词上，异步补标。

匹配规则（保守优先，宁可不出建议也不误导）：
  * 义项按标点拆成 gloss（ECDICT 一行里常塞多个义项：bank → "n. 银行, 堤, 岸"）；
  * 与译文的最长公共子串 ≥2 字才算命中；单字义项（岸/堤）要求全句唯一；
  * 最高分并列 → 视为分不清，不出建议；
  * 只在卡片上加一条「本句语境：…」，词典义项一条不删、顺序不动。
"""
from __future__ import annotations

import re
import threading
from collections import OrderedDict

from PySide6.QtCore import QObject, Signal

from .supervisor import qwen_available

_POS_RE = re.compile(r"^([a-z]+\.)\s*(.*)$", re.I)
_SPLIT_RE = re.compile(r"[,，;；]")
_STOP = set("的地得了着过是在有和与及或就都也很不我你他她它这那之其被把为对从向于以而则个些种")

MAX_GLOSSES = 12


def split_glosses(senses, limit: int = MAX_GLOSSES) -> list[str]:
    """把 'n. 银行, 堤, 岸' 拆成 ['n. 银行', 'n. 堤', 'n. 岸']，保持原顺序。"""
    out: list[str] = []
    for line in senses or []:
        text = str(line).strip()
        if not text:
            continue
        m = _POS_RE.match(text)
        pos, body = (m.group(1), m.group(2)) if m else ("", text)
        for part in _SPLIT_RE.split(body):
            g = part.strip(" .。·")
            if not g:
                continue
            item = f"{pos} {g}".strip()
            if item not in out:
                out.append(item)
            if len(out) >= limit:
                return out
    return out


def gloss_body(gloss: str) -> str:
    m = _POS_RE.match(gloss.strip())
    body = (m.group(2) if m else gloss).strip()
    return re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", body)


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度。a 是义项（短），b 是整行译文。"""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ca = a[i - 1]
        for j in range(1, len(b) + 1):
            if ca == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def pick_gloss(glosses, translation: str) -> tuple[int, str]:
    """返回 (义项下标, 理由)；判断不了就 (-1, 原因)。"""
    zh = re.sub(r"\s+", "", translation or "")
    if not zh or len(glosses) < 2:
        return -1, "没有译文或义项不足"
    scored: list[tuple[int, int, str]] = []
    for i, g in enumerate(glosses):
        body = gloss_body(g)
        if not body:
            continue
        scored.append((i, _lcs_len(body, zh), body))
    if not scored:
        return -1, "义项为空"
    top = max(s for _, s, _ in scored)
    winners = [(i, body) for i, s, body in scored if s == top]
    if top >= 2:
        if len(winners) > 1:
            return -1, "多个义项并列"
        return winners[0][0], f"译文含「{winners[0][1]}」"
    if top == 1:
        body = winners[0][1] if len(winners) == 1 else ""
        if len(body) == 1 and body not in _STOP:
            return winners[0][0], f"译文含「{body}」"
        return -1, "只匹配到单字，分不清"
    return -1, "译文里没有对应词义"


# 译文没命中时（意译把词换了说法，如 bank of the river → 河边），
# 才退回本地 Qwen 选编号；这条路径要起 1.5B 进程，只做出问题的少数词。
_SYSTEM = ("你是词典义项排序器。根据句子判断该词在句中的词性和意思，从义项里选最贴合的一条。"
           "只输出编号数字，不要解释。参考示例：\n"
           "例1 句子：He sat on the bank of the river. 单词：bank\n"
           "义项：1. n. 银行 2. n. 堤 3. n. 岸\n答案：3\n"
           "例2 句子：I need to charge my phone. 单词：charge\n"
           "义项：1. n. 费用 2. n. 指控 3. vt. 使充电\n答案：3\n"
           "例3 句子：She works at a bank. 单词：bank\n"
           "义项：1. n. 银行 2. n. 岸\n答案：1\n")


def parse_index(raw: str, n: int) -> int:
    for tok in re.findall(r"\d+", raw or ""):
        try:
            v = int(tok)
        except ValueError:
            continue
        return v - 1 if 1 <= v <= n else -1
    return -1


class SenseRanker(QObject):
    """模型兜底（异步）。与语境监督环共用同一个 QwenChat，避免第二个服务进程。"""

    ranked = Signal(str, str, int, str)     # word, sentence, index, gloss

    def __init__(self, chat, cache_size: int = 256):
        super().__init__()
        self.chat = chat
        self._cache: OrderedDict[tuple, int] = OrderedDict()
        self._cache_size = cache_size
        self._lock = threading.Lock()
        self._chat_lock = threading.Lock()

    def available(self) -> bool:
        return self.chat is not None and qwen_available()

    def _key(self, word: str, sentence: str) -> tuple:
        return (word.strip().lower(), re.sub(r"\s+", " ", sentence.strip().lower())[:400])

    def request(self, word: str, sentence: str, senses) -> None:
        glosses = split_glosses(senses)
        if not self.available() or len(glosses) < 2 or not sentence.strip():
            return
        key = self._key(word, sentence)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            if 0 <= hit < len(glosses):
                self.ranked.emit(word, sentence, hit, glosses[hit])
            return
        threading.Thread(target=self._work, args=(word, sentence, glosses, key),
                         daemon=True, name="sense-rank").start()

    def _work(self, word: str, sentence: str, glosses: list[str], key: tuple):
        idx = -1
        try:
            user = (f"句子：{sentence.strip()[:300]}\n"
                    f"单词：{word}\n义项：\n"
                    + "\n".join(f"{i + 1}. {g}" for i, g in enumerate(glosses)))
            with self._chat_lock:
                raw = self.chat.chat(_SYSTEM, user, max_tokens=10, temperature=0.0)
            idx = parse_index(raw, len(glosses))
        except Exception:
            idx = -1
        if idx >= 0:
            with self._lock:
                self._cache[key] = idx
                self._cache.move_to_end(key)
                while len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
        self.ranked.emit(word, sentence, idx, glosses[idx] if idx >= 0 else "")

