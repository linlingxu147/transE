"""学习模式（第二轮重设计 ⑤）：行间注 + 点词查词典 + 生词本。

膜在学习模式下常驻、显示行间注（保留英文原文），鼠标可点：
点某个英文词 → 词卡弹出离线释义（dict_zh），可一键加入生词本。
生词本持久化到 data/vocab.json，可导出 Markdown 复习。

定位：把"看懂"变成"学会"。面向 CET-4/6 / 英文阅读场景，原文不消失，
释义按需出现，生词沉淀可复习。不做个人语料飞轮（用户判定实用性不大）。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import dict_zh
from .log import get_logger

DATA = Path(__file__).resolve().parent.parent / "data"


def lookup_word(word: str) -> str:
    w = word.strip().lower().strip(".,:;!?()[]{}\"'")
    if not w:
        return ""
    return dict_zh.WORDS.get(w) or dict_zh.PHRASES.get(w) or ""


def save_meaning(entry: dict, limit: int = 2, max_len: int = 200) -> str:
    """给生词本用的释义：中文义项 → 领域义 → 英文定义，尽量不留空。

    ECDICT 里有一批词的 translation 整行都是 `[计] 联机` 这种领域标注，
    拆解后 senses 为空；只取 senses 会让这些词收藏成空释义。
    """
    for key in ("senses", "extra", "definition"):
        items = [str(x).strip() for x in (entry.get(key) or []) if str(x).strip()]
        if items:
            return "；".join(items[:limit])[:max_len]
    return ""


class VocabBook:
    def __init__(self, path: Path | None = None):
        self.path = path or (DATA / "vocab.json")
        self._items: list[dict] = []
        self.load()

    def load(self):
        try:
            raw = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            self._items = []          # 第一次跑：没有文件是正常状态，不用留档
            return
        except Exception:
            # 损坏一次就整本丢光太狠：先把坏文件挪开留档，再从头开始
            get_logger("vocab").warning("生词本解析失败，改名留档：%s", self.path,
                                        exc_info=True)
            try:
                self.path.replace(self.path.with_name(self.path.name + ".corrupt"))
            except OSError:
                get_logger("vocab").warning("留档改名失败", exc_info=True)
            self._items = []
            return
        # 合法 JSON 但结构不对（被手改成 dict / 塞进 null）：以前直接赋给
        # _items，之后 add() 与 export_md() 迭代到 str 就在界面上炸掉
        if not isinstance(raw, list):
            get_logger("vocab").warning(
                "生词本结构异常（%s 而非 list），按空本处理：%s",
                type(raw).__name__, self.path)
            raw = []
        self._items = [it for it in raw
                       if isinstance(it, dict) and str(it.get("word") or "").strip()]

    def save(self):
        """原子写：写到一半崩掉，下一次 load 就整本生词都没了。"""
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._items, ensure_ascii=False, indent=2), "utf-8")
            tmp.replace(self.path)
        except Exception:
            # 静默的话表现就是"加进生词本了，重开又没了"
            get_logger("vocab").warning("生词本保存失败：%s", self.path, exc_info=True)
            try:
                tmp.unlink()
            except OSError:
                pass

    def add(self, word: str, meaning: str, context: str = "") -> bool:
        w = word.strip()
        if not w:
            return False
        for it in self._items:
            if it["word"].lower() == w.lower():
                return False
        self._items.append({"word": w, "meaning": meaning, "context": context,
                            "ts": time.time()})
        self.save()
        return True

    def remove(self, word: str):
        self._items = [it for it in self._items if it["word"].lower() != word.lower()]
        self.save()

    def all(self) -> list[dict]:
        return list(reversed(self._items))

    def __len__(self):
        return len(self._items)

    def export_md(self, path: Path) -> Path:
        lines = ["# 生词本", "", f"共 {len(self._items)} 词 · 导出于 {time.strftime('%Y-%m-%d %H:%M')}", ""]
        for it in self.all():
            lines.append(f"- **{it.get('word', '')}** — {it.get('meaning') or '（待补释义）'}")
            if it.get("context"):
                lines.append(f"  - 语境：{it['context']}")
        path.write_text("\n".join(lines), "utf-8")
        return path
