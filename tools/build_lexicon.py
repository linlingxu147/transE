"""把 ECDICT 的 ecdict.csv 建成查询用 sqlite。

用法：
    python tools/build_lexicon.py [csv路径] [db路径]

产物表：
    words(word, phonetic, definition, translation, pos, collins, oxford, tag,
          bnc, frq, exchange, lemma)      word 走 NOCASE 主键
    forms(form, lemma)                    running -> run 这类词形反查

只保留有中文释义的词条；纯符号/超长垃圾词丢掉。
"""
from __future__ import annotations

import csv
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "dict" / "ecdict.csv"
DST = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "data" / "dict" / "ecdict.db"

COLS = ["word", "phonetic", "definition", "translation", "pos", "collins",
        "oxford", "tag", "bnc", "frq", "exchange", "detail", "audio"]


def parse_exchange(raw: str) -> list[tuple[str, str]]:
    """'p:went/d:gone/i:going/3:goes' -> [('went','p'), ...]"""
    out = []
    for part in (raw or "").split("/"):
        if ":" not in part:
            continue
        tag, _, form = part.partition(":")
        form = form.strip().lower()
        # 0/1 是"原型 / 原型变体"，值指向的是本词的原形，不是本词的变形，
        # 反向索引用不着；留着会把 perceive 记成 perceived 的变形。
        if tag.strip() in ("0", "1"):
            continue
        if form and form.isascii():
            out.append((form, tag.strip()))
    return out


def _int(val) -> int:
    """ECdict 的 collins/oxford/bnc/frq 偶尔是空串或脏值，int() 会直接崩。"""
    try:
        return int(str(val or "0").strip() or 0)
    except (TypeError, ValueError):
        return 0


def main() -> int:
    if not SRC.exists():
        print(f"找不到词库：{SRC}")
        return 1
    t0 = time.time()
    # 先建到 .tmp，全部成功再顶替旧库：原地 unlink 的话，中途出错（脏
    # collins、磁盘满、Ctrl-C）就把用户手上唯一能用的词库删掉了
    tmp = DST.with_suffix(DST.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    tmp.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(tmp))
    db.executescript("""
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA temp_store=MEMORY;
        CREATE TABLE words(
            word TEXT PRIMARY KEY COLLATE NOCASE,
            phonetic TEXT, definition TEXT, translation TEXT,
            pos TEXT, collins INT, oxford INT, tag TEXT,
            bnc INT, frq INT, exchange TEXT, lemma TEXT
        );
        CREATE TABLE forms(form TEXT COLLATE NOCASE PRIMARY KEY, lemma TEXT, kind TEXT);
        CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
    """)
    rows, forms = [], []
    kept = skipped = 0
    with SRC.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        rd = csv.DictReader(fh)
        for r in rd:
            w = (r.get("word") or "").strip()
            tr = (r.get("translation") or "").strip()
            if not w or not tr or len(w) > 64:
                skipped += 1
                continue
            if not any(ch.isalnum() for ch in w):
                skipped += 1
                continue
            rows.append((
                w, (r.get("phonetic") or "").strip(), (r.get("definition") or "").strip(),
                tr, (r.get("pos") or "").strip(),
                _int(r.get("collins")), _int(r.get("oxford")),
                (r.get("tag") or "").strip(),
                _int(r.get("bnc")), _int(r.get("frq")),
                (r.get("exchange") or "").strip(), "",
            ))
            for form, kind in parse_exchange(r.get("exchange") or ""):
                if form != w.lower():
                    forms.append((form, w, kind))
            kept += 1
            if len(rows) >= 5000:
                db.executemany("INSERT OR IGNORE INTO words VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                rows.clear()
    if rows:
        db.executemany("INSERT OR IGNORE INTO words VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    # 词形表：同一 form 可能对应多个词，保留首个（最常见）
    db.executemany("INSERT OR IGNORE INTO forms VALUES (?,?,?)", forms)
    db.executescript("""
        CREATE INDEX idx_forms ON forms(form);
        CREATE INDEX idx_frq ON words(frq) WHERE frq > 0;
    """)
    n_words = db.execute("SELECT COUNT(*) FROM words").fetchone()[0]
    n_forms = db.execute("SELECT COUNT(*) FROM forms").fetchone()[0]
    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("source", str(SRC)), ("built_at", time.strftime("%Y-%m-%d %H:%M:%S")),
        ("words", str(n_words)), ("forms", str(n_forms)),
    ])
    db.commit()
    db.execute("VACUUM")
    db.close()
    tmp.replace(DST)
    size = DST.stat().st_size / 1024 / 1024
    print(f"words={n_words} forms={n_forms} skipped={skipped} "
          f"size={size:.1f}MB 用时 {time.time() - t0:.1f}s -> {DST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
