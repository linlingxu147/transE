"""生成人工复核清单：把最可能出错的译文排到前面。

全量一两万条不可能逐条读。这里按"结构性错误 + 统计异常"打分排序，
人只看前 200 条就能覆盖大部分真问题；再附一份随机抽样做盲检。
"""
from __future__ import annotations

import argparse
import html
import json
import random
import re
from pathlib import Path

_SEV = {"reject": 100, "review": 30, "ok": 0}


def _strip_tags(s: str) -> str:
    """去掉 Ren'Py `{w=0.2}` / `{b}` 这类标记：里面的数字不是正文数字，
    不剥掉会让每一条带停顿的台词都误报"数字不一致"。"""
    return re.sub(r"\{[^}]*\}", "", s or "")


def _digits(s: str) -> str:
    return "".join(sorted(set(re.findall(r"\d", _strip_tags(s)))))


def _proper_nouns(src: str) -> list[str]:
    words = re.findall(r"\b[A-Z][a-zA-Z]{2,}\b", src or "")
    return [w for w in words if w not in {"The", "This", "That", "There", "Then", "What",
                                          "When", "Where", "Why", "How", "She", "You", "But"}]


def risk(row: dict, variant_srcs: set[str]) -> tuple[int, list[str]]:
    src, dst = row.get("src") or "", row.get("dst") or ""
    score = _SEV.get(row.get("severity"), 0)
    flags: list[str] = list(row.get("issues") or [])
    if row.get("severity") == "reject":
        score += 20

    ls, ld = len(_strip_tags(src).strip()), len(_strip_tags(dst).strip())
    if ls and ld:
        r = ld / ls
        if r < 0.45 or r > 2.3:
            score += 25
            flags.append(f"长度异常 {r:.2f}")
        elif r < 0.6 or r > 1.9:
            score += 10
            flags.append(f"长度偏 {r:.2f}")

    if _digits(src) and _digits(src) != _digits(dst):
        score += 20
        flags.append("数字不一致")

    pn = _proper_nouns(src)
    if pn and not re.search(r"[A-Za-z]{2,}", dst):
        score += 8
        flags.append("专名可能未处理")

    if ls <= 12 and ld > ls * 3:
        score += 12
        flags.append("短句译得过长")

    if src in variant_srcs:
        score += 15
        flags.append("同文多译")

    return score, flags


def build(work: Path, out: Path, top: int = 300, sample: int = 60,
          ref_path: Path | None = None) -> Path:
    rows = [json.loads(line) for line in
            (work / "translations.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    ref: dict[str, str] = {}
    if ref_path and ref_path.is_file():
        ref = json.loads(ref_path.read_text(encoding="utf-8"))

    seen: dict[str, set[str]] = {}
    for r in rows:
        seen.setdefault(r["src"], set()).add(r["dst"])
    variant_srcs = {s for s, d in seen.items() if len(d) > 1}

    scored = []
    for r in rows:
        sc, fl = risk(r, variant_srcs)
        scored.append((sc, fl, r))
    scored.sort(key=lambda x: (-x[0], x[2].get("file", "")))

    picked = scored[:top]
    rest = [x for x in scored[top:] if x[2].get("severity") == "ok"]
    random.seed(2026)
    picked += random.sample(rest, min(sample, len(rest)))

    head = ("<meta charset='utf-8'><title>复核清单</title><style>"
            "body{font:14px/1.6 system-ui,'Microsoft YaHei';margin:24px;color:#1b1b1b}"
            "table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #e5e5e5;"
            "padding:8px;vertical-align:top;text-align:left}h1{font-size:18px}"
            ".risk{font-weight:600;color:#b3261e}.tag{background:#fdecea;color:#b3261e;"
            "border-radius:4px;padding:1px 5px;font-size:12px;margin-right:4px;display:inline-block}"
            ".ref{color:#0b6b3a}.en{color:#444}code{color:#666;font-size:12px}</style>"
            f"<h1>复核清单 · 共 {len(rows)} 条，列出风险最高的 {len(picked)} 条</h1>"
            "<p>按风险分降序；末尾是随机抽样（盲检用）。结构错误来自质检，"
            "统计项（长度、数字、专名）只是可疑信号，需要人判断。</p>"
            "<table><tr><th>风险</th><th>位置</th><th>原文</th><th>我们的译文</th>"
            "<th>现有人工译文</th></tr>")

    body = []
    for sc, fl, r in picked:
        key = f"{r.get('file','')}|{r.get('path','')}"
        tags = "".join(f"<span class='tag'>{html.escape(t)}</span>" for t in dict.fromkeys(fl))
        body.append(
            f"<tr><td class='risk'>{sc}</td>"
            f"<td><code>{html.escape(key)}</code><br>{tags}</td>"
            f"<td class='en'>{html.escape(r.get('src') or '')}</td>"
            f"<td>{html.escape(r.get('dst') or '')}</td>"
            f"<td class='ref'>{html.escape(ref.get(key, ''))}</td></tr>")
    out.write_text(head + "".join(body) + "</table>", encoding="utf-8")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("work", type=Path)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--top", type=int, default=300)
    ap.add_argument("--sample", type=int, default=60)
    ap.add_argument("--ref", type=Path, default=None)
    a = ap.parse_args()
    target = a.out or (a.work / "review.html")
    print(build(a.work, target, a.top, a.sample, a.ref))
