"""命令行入口。

  python -m tools.gametrans extract   <游戏目录> --work W
  python -m tools.gametrans translate --work W --backend stub|local|openai
  python -m tools.gametrans validate  --work W
  python -m tools.gametrans build     --work W
  python -m tools.gametrans apply     --work W patch.zip
  python -m tools.gametrans restore   --work W
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .project import Project, human
from .translator import build as build_translator


def _settings() -> dict:
    p = Path(__file__).resolve().parents[2] / "settings.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gametrans", description="游戏文件预翻译流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ex = sub.add_parser("extract", help="扫描游戏目录，抽取待翻译文本")
    p_ex.add_argument("game")
    p_ex.add_argument("--work", default="work")
    p_ex.add_argument("--include",
                      default="*.json,*.csv,*.tsv,*.txt,*.rxdata,*.rvdata,*.rvdata2,*.locres")
    p_ex.add_argument("--exclude", default="")

    p_tr = sub.add_parser("translate", help="批量翻译已抽取的文本")
    p_tr.add_argument("--work", default="work")
    p_tr.add_argument("--backend", default="stub", choices=["stub", "local", "openai"])
    p_tr.add_argument("--model", default=None)
    p_tr.add_argument("--target", default="zh")
    p_tr.add_argument("--source", default="en", help="源语言，日文用 ja")
    p_tr.add_argument("--fresh", action="store_true", help="不续跑，从头翻译")

    for name, helptext in (("validate", "质检并生成报告"),
                           ("restore", "从备份还原游戏文件")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--work", default="work")

    p_b = sub.add_parser("build", help="生成补丁包")
    p_b.add_argument("--work", default="work")
    p_b.add_argument("--allow-fail", action="store_true")

    p_a = sub.add_parser("apply", help="把补丁写回游戏目录")
    p_a.add_argument("--work", default="work")
    p_a.add_argument("patch")
    p_a.add_argument("--force", action="store_true", help="忽略哈希校验")

    p_f = sub.add_parser("fonts", help="检查字体能否显示译文，可选修复")
    p_f.add_argument("--work", default="work")
    p_f.add_argument("--fix", default="", choices=["", "css", "replace"],
                     help="css=补回退链（Web 游戏）；replace=用系统中文子集替换字体")
    p_f.add_argument("--fallback", default="Microsoft YaHei")

    p_s = sub.add_parser("stats", help="查看当前工程状态")
    p_s.add_argument("--work", default="work")

    p_d = sub.add_parser("demo", help="生成合成游戏目录，用于跑通全流程")
    p_d.add_argument("--dir", default="demo_game")

    sub.add_parser("selftest", help="合成文件自检 Marshal / locres 读写往返")

    a = ap.parse_args(argv)

    if a.cmd == "selftest":
        from .selftest import run
        return run()

    if a.cmd == "demo":
        from .demo_seed import seed
        p = seed(a.dir)
        print(f"已生成演示目录：{p}")
        print(f"下一步：python -m tools.gametrans extract \"{p}\" --work demo_work")
        return 0

    if a.cmd == "extract":
        inc = tuple(x.strip() for x in a.include.split(",") if x.strip())
        exc = tuple(x.strip() for x in a.exclude.split(",") if x.strip())
        proj = Project(a.game, a.work)
        units = proj.extract(inc, exc)
        from collections import Counter
        c = Counter(u.file.split("/")[0] for u in units)
        for k, v in c.most_common(10):
            print(f"  {k:<24} {human(v)}")
        return 0

    proj = Project(".", a.work)

    if a.cmd == "translate":
        cfg = _settings()
        tr = build_translator(a.backend, cfg, a.model)
        proj.translate(tr, a.target, a.source, resume=not a.fresh)
        return 0

    if a.cmd == "validate":
        r = proj.validate()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r["gate_ok"] else 1

    if a.cmd == "build":
        proj.build(allow_fail=a.allow_fail)
        return 0

    if a.cmd == "apply":
        proj.apply(a.patch, force=a.force)
        return 0

    if a.cmd == "restore":
        proj.restore()
        return 0

    if a.cmd == "fonts":
        from .fonts import (analyze, fix_css, replace_font, report_md, scan)
        units = proj.translations()
        texts = [r["dst"] for r in units.values()]
        result = analyze(proj.root, texts)
        (Path(a.work) / "font-report.md").write_text(report_md(result), encoding="utf-8")
        print(json.dumps({"verdict": result["verdict"], "chars": result["chars"],
                          "fonts": result["fonts"]}, ensure_ascii=False, indent=2))
        if not a.fix:
            return 0 if not any(f.get("missing") for f in result["fonts"]) else 1
        if a.fix == "css":
            n = fix_css(proj.root, a.fallback)
            print(f"已给 {n} 个 CSS 补上回退字体链")
            return 0
        from .fonts import used_chars
        chars = used_chars(texts)
        done = 0
        for f in scan(proj.root):
            if not f.codepoints or not f.missing(chars):
                continue
            try:
                print(replace_font(f, chars))
                done += 1
            except Exception as e:
                print(f"替换失败 {f.path.name}: {e}")
        return 0 if done or not any(f.get("missing") for f in result["fonts"]) else 1

    if a.cmd == "stats":
        for f in ("units.jsonl", "translations.jsonl", "report.json"):
            p = Path(a.work) / f
            print(f"{f:<20} {'存在' if p.exists() else '缺失'}")
        rp = Path(a.work) / "report.json"
        if rp.exists():
            print(rp.read_text(encoding="utf-8"))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())