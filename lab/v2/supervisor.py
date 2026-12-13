"""E3 — 语境监督环（System 2）实测（第二轮重设计）。

主张：快环（Hy-MT3，~150ms）保持不变；另设一个慢环"监督者"（本地 Qwen1.5B），
在屏幕/页面切换时异步跑一次，产出 {主题, 语域, 自动术语表}，注入快环的 system prompt。
收益：歧义 UI 词按语境译对、整屏术语一致；代价：监督者每屏一次（异步），不拖慢逐行翻译。

对照：同一批歧义词，(a) Hy-MT3 无上下文 vs (b) Hy-MT3 + 监督者术语表。
两个语境（酒店预订 / 文件编辑器）证明同一个词必须随语境变译。
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
V2 = Path(__file__).resolve().parent
EV = V2 / "evidence"
sys.path.insert(0, str(ROOT / "lab"))

import labkit  # noqa: E402

WORDS = ["Book", "Open", "Charge", "Lead", "Apply"]
EXPECT = {
    "hotel": {"Book": "预订", "Open": "可预订", "Charge": "费用",
              "Lead": "主要入住人", "Apply": "应用"},
    "editor": {"Book": "书籍", "Open": "打开", "Charge": "充电",
               "Lead": "引导", "Apply": "应用"},
}
SCREENS = {
    "hotel": ("Hotel booking app",
              "Book now\nOpen dates\nCharge per night\nLead guest\n"
              "Apply filters\nSave search\nRoom type\nFree cancellation"),
    "editor": ("File editor app",
               "Open file\nBook library\nCharge battery\nLead author\n"
               "Apply changes\nSave as\nRestore defaults"),
}
CONSIST = ["Open the Workspace settings", "Workspace members",
           "Export Workspace data", "Workspace permissions", "Leave Workspace"]


def supervisor(qwen, app_name, screen):
    system = ("你是屏幕语境分析器。读整屏文字，只输出一个 JSON 对象："
              '{"topic":"一句话主题","register":"ui|document|subtitle",'
              '"glossary":{"英文术语":"固定中文译法"}}。'
              "glossary 收录屏内会被反复翻译、且有歧义的词，译法要符合该应用语境。不要输出别的。")
    txt, ms = qwen.chat(system, f"应用：{app_name}\n屏幕文字：\n{screen}",
                        max_tokens=300, temperature=0.1)
    m = re.search(r"\{.*\}", txt, re.S)
    gloss, topic, register = {}, "", "ui"
    if m:
        try:
            obj = json.loads(m.group(0))
            gloss = obj.get("glossary", {}) or {}
            topic = obj.get("topic", "")
            register = obj.get("register", "ui")
        except Exception:
            pass
    return {"topic": topic, "register": register, "glossary": gloss,
            "raw": txt, "ms": round(ms, 1)}


def mt_with_context(mt, word, sup):
    base = mt._engine._base
    gloss = "; ".join(f"{k}={v}" for k, v in sup["glossary"].items())
    system = (f"You are a translation engine. Translate the user text into Simplified Chinese. "
              f"Screen topic: {sup['topic']}. Register: {sup['register']}. "
              f"Glossary (must use these renderings): {gloss}. "
              "Output only the translation, no explanation.")
    body = {"messages": [{"role": "system", "content": system},
                         {"role": "user", "content": word}],
            "temperature": 0.0, "max_tokens": 64}
    t0 = time.perf_counter()
    req = urllib.request.Request(base + "/v1/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    out = data["choices"][0]["message"]["content"].strip()
    return out, (time.perf_counter() - t0) * 1000


def main():
    qwen = labkit.QwenServer()
    mt = labkit.LocalMt()
    if not mt.load():
        print("Hy-MT3 不可用:", mt.error)
        return
    report = {"engine": mt.name, "contexts": {}}
    for ctx, (app_name, screen) in SCREENS.items():
        sup = supervisor(qwen, app_name, screen)
        rows = []
        base_score = ctx_score = 0
        base_ms = ctx_ms = 0.0
        for w in WORDS:
            b, _name, bms = mt.translate(w, "zh")
            c, cms = mt_with_context(mt, w, sup)
            exp = EXPECT[ctx][w]
            bok = exp in b
            cok = exp in c
            base_score += bok; ctx_score += cok
            base_ms += bms; ctx_ms += cms
            rows.append({"word": w, "expect": exp, "baseline": b,
                         "with_context": c, "base_ok": bok, "ctx_ok": cok})
        report["contexts"][ctx] = {
            "supervisor": sup,
            "baseline_correct": f"{base_score}/{len(WORDS)}",
            "context_correct": f"{ctx_score}/{len(WORDS)}",
            "baseline_mt_ms_avg": round(base_ms / len(WORDS), 1),
            "context_mt_ms_avg": round(ctx_ms / len(WORDS), 1),
            "rows": rows,
        }
        print(f"== {ctx} == 监督者 {sup['ms']}ms  glossary={sup['glossary']}")
        for r in rows:
            print(f"  {r['word']:7s} 期望={r['expect']:6s} 基线={r['baseline']:8s} "
                  f"语境={r['with_context']:8s} {'✓' if r['ctx_ok'] else '✗'}")
    # 整短语对照（真实使用场景：译整行而非单词）
    phrases = ["Book now", "Open dates", "Charge per night", "Lead guest", "Apply filters"]
    wrong_domain = ["书", "充电", "领先", "铅"]
    sup_h = supervisor(qwen, *SCREENS["hotel"])
    prows = []
    b_wrong = c_wrong = 0
    for ph in phrases:
        b, _, _ = mt.translate(ph, "zh")
        c, _ = mt_with_context(mt, ph, sup_h)
        bw = any(w in b for w in wrong_domain)
        cw = any(w in c for w in wrong_domain)
        b_wrong += bw; c_wrong += cw
        prows.append({"phrase": ph, "baseline": b, "with_context": c,
                      "base_wrong_domain": bw, "ctx_wrong_domain": cw})
    report["phrases_hotel"] = {
        "supervisor_glossary": sup_h["glossary"],
        "baseline_wrong_domain": f"{b_wrong}/{len(phrases)}",
        "context_wrong_domain": f"{c_wrong}/{len(phrases)}",
        "rows": prows}
    print("== 整短语(hotel) ==")
    for r in prows:
        print(f"  {r['phrase']:18s} 基线={r['baseline']:12s} 语境={r['with_context']}")
    # 术语一致性
    sup = {"topic": "团队协作软件", "register": "ui",
           "glossary": {"Workspace": "工作区"}}
    outs = []
    for s in CONSIST:
        o, _ = mt_with_context(mt, s, sup)
        outs.append(o)
    report["consistency"] = {"glossary": sup["glossary"], "outputs": outs,
                             "all_contain": all("工作区" in o for o in outs)}
    print("== 一致性 ==", outs, "全部含'工作区':", report["consistency"]["all_contain"])
    qwen.close(); mt.close()
    (EV / "supervisor.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print(f"\n已写入 {EV / 'supervisor.json'}")


if __name__ == "__main__":
    main()