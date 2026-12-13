"""同一批文本跑多组采样参数 / system 变体，出对照表。

背景：混元模型卡给的是 temperature 0.7 / top_p 0.6 / top_k 20 /
repetition_penalty 1.05，并写明"模型没有默认 system_prompt"。但那组是给
"人读的整段翻译"调的；本项目的协议是逐行对齐上屏，温度一高就会多吐行、
调换行序，_batch 的行数校验随之整批重译。到底值不值，只能拿真机比。

用法：
    python tools/ab_mt.py                       # 默认 5 组，用内置游戏文本
    python tools/ab_mt.py --texts my.txt        # 一行一条，自己给样本
    python tools/ab_mt.py --save out.md         # 结果落盘，便于逐条比对
    python tools/ab_mt.py --only full@0.2,off@0.2

只启动一次 llama-server：采样参数与 system 都是实例字段，换组只改字段，
不重启进程（重启一次 1–3 秒）。
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.models import by_id, load_local  # noqa: E402

# 一组混合样本：界面短词、带占位符/快捷键的长句、游戏专有术语。
# 短词看术语是否统一，长句看语序和完整性，术语句专门看"gank/aggro"这类词。
DEFAULT_TEXTS = [
    "Back",
    "Master Volume",
    "Graphics Quality",
    "Apply",
    "Your party has been wiped out. Return to the last checkpoint?",
    "Gank the mid lane before the objective spawns.",
    "Press [E] to interact",
    "Aggro reset - the boss will regenerate health.",
    "Loading... 87%",
    "Daily rewards: 120 Gold, 1 Rare Rune",
    "You cannot fast travel while enemies are nearby.",
    "Season 3 ends in 2d 14h",
]

# (system 变体, 温度)。full@0.0 是改动前的行为，留作对照基线。
DEFAULT_VARIANTS = ["full@0.0", "full@0.2", "minimal@0.2", "off@0.2", "full@0.7"]


def _parse(spec: str) -> tuple[str, float]:
    name, _, temp = spec.partition("@")
    return (name or "full"), float(temp or 0.2)


def _align(raw: str, n: int) -> str:
    """整批请求的行数对不齐没有——多一行少一行都要整批重译。"""
    got = len([l for l in raw.splitlines() if l.strip()])
    if got == n:
        return f"对齐 {got}/{n}"
    return f"**{got}/{n}**"


def run(model_id: str, texts: list[str], variants: list[str], target: str,
        repeat: int) -> list[dict]:
    spec = by_id(model_id)
    if spec is None:
        raise SystemExit(f"未知模型：{model_id}")
    if not spec.installed:
        raise SystemExit(f"{spec.name} 尚未下载")

    eng = load_local(spec)
    rows: list[dict] = []
    try:
        for v in variants:
            system, temp = _parse(v)
            eng.system = system
            eng.sampling = dict(eng.sampling, temperature=temp)

            raw = eng._post(texts, target)          # 探一次对齐（单次请求）
            align = _align(raw, len(texts))

            ms: list[float] = []
            out: list[str] = []
            for _ in range(repeat):
                t0 = time.perf_counter()
                out = eng.translate(texts, target)  # 含行数不齐后的补译
                ms.append((time.perf_counter() - t0) * 1000)
            rows.append({
                "variant": v, "align": align,
                "ms": statistics.median(ms), "out": out,
            })
            print(f"  {v:<14} {align:<14} {statistics.median(ms):6.0f} ms",
                  file=sys.stderr)
    finally:
        eng.close()
    return rows


def _report(rows: list[dict], texts: list[str], save: str | None) -> None:
    head = "| # | 原文 |" + "".join(f" {r['variant']} |" for r in rows)
    sep = "|---|---|" + "---|" * len(rows)
    lines = [f"耗时中位数：" + "、".join(
        f"{r['variant']} {r['ms']:.0f}ms / {r['align']}" for r in rows), "",
        head, sep]
    for i, src in enumerate(texts):
        cells = []
        for r in rows:
            val = r["out"][i] if i < len(r["out"]) else ""
            cells.append((val or "**（空）**").replace("|", "\\|"))
        lines.append(f"| {i + 1} | {src} | " + "".join(f" {c} |" for c in cells))
    body = "\n".join(lines)
    print(body)
    if save:
        Path(save).write_text(body + "\n", encoding="utf-8")
        print(f"\n已写入 {save}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="翻译参数 A/B 对照")
    ap.add_argument("--model", default="hymt3-1.8b-q4")
    ap.add_argument("--target", default="zh")
    ap.add_argument("--texts", default="", help="样本文件，一行一条")
    ap.add_argument("--only", default="", help="逗号分隔，如 full@0.2,off@0.2")
    ap.add_argument("--repeat", type=int, default=1, help="每组重复次数，取中位数")
    ap.add_argument("--save", default="", help="把对照表写到这个文件")
    args = ap.parse_args(argv)

    if args.texts:
        texts = [l.rstrip("\n") for l in
                 Path(args.texts).read_text(encoding="utf-8").splitlines() if l.strip()]
    else:
        texts = DEFAULT_TEXTS
    variants = [v.strip() for v in args.only.split(",") if v.strip()] or DEFAULT_VARIANTS

    print(f"{len(texts)} 条样本 × {len(variants)} 组对照", file=sys.stderr)
    rows = run(args.model, texts, variants, args.target, max(1, args.repeat))
    _report(rows, texts, args.save or None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
