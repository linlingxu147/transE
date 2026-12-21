"""工程层：一次预翻译的完整生命周期。

extract → translate → validate → build → apply / restore

关键约定：永远不原地改游戏文件。build 产出的是镜像目录 + 清单，
apply 才落盘，且先按 sha256 校验、再备份、最后写入。
游戏更新后哈希对不上就拒绝覆盖，避免把旧译文硬盖到新版本资源上。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import zipfile
from collections import Counter
from pathlib import Path

from .adapters import pick
from .guard import check, repair
from .markup import inner_texts, mask_spans, unmask_spans
from .units import Unit, load_units, save_units

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "backup", "patch"}
DEFAULT_INCLUDE = ("*.json", "*.csv", "*.tsv", "*.txt", "*.strings", "*.lang",
                   "*.rxdata", "*.rvdata", "*.rvdata2", "*.locres",
                   "*.png", "*.jpg", "*.jpeg", "*.bmp", "*.webp",
                   "*.rpy",
                   # 新增：gettext / XML / YAML / INI / Lua / Apple .strings
                   "*.po", "*.pot", "*.xml", "*.resx",
                   "*.yaml", "*.yml", "*.ini", "*.cfg", "*.conf", "*.lua")

# JSONL 必须按 "\n" 切，不能用 str.splitlines()：真实游戏里存在 \x85 / \u2028
# 这类字符（Ruby 字符串的 NEL、行分隔符），splitlines 会把一条记录劈成两半。
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029]")


def _iter_jsonl(path: Path):
    """逐行读 JSONL；末行被中断写坏时只跳过那一行，不拖垮整个工程。"""
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.rstrip("\r\n")
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as e:
                print(f"[warn] {path.name} 第 {i} 行损坏，已跳过：{e}", flush=True)


def _safe_rel(name: str) -> str:
    """校验补丁里的相对路径：不接受绝对路径或任何向上一层。"""
    rel = str(name).replace("\\", "/")
    if (not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel)
            or any(part == ".." for part in rel.split("/"))):
        raise ValueError(f"补丁包含非法路径：{name!r}")
    return rel


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    """Zip Slip 防护：先全量校验，再解压。补丁来自外部，不能相信成员名。"""
    for info in zf.infolist():
        _safe_rel(info.filename)
    zf.extractall(dest)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: int) -> str:
    return f"{n:,}"


def _norm_cmp(text: str) -> str:
    """比对用的归一化：去空白、去尾部标点。`返回` 与 `返回。` 视为同一译法。"""
    return re.sub(r"\s+", "", text or "").rstrip("。．.!！?？;；,，、")


def _term_in_source(src: str, term: str) -> bool:
    """术语是否出现在原文里。英文按词边界匹配，避免 `Fire` 命中 `Firefly`。"""
    if not term:
        return False
    if re.fullmatch(r"[A-Za-z0-9_ .'-]+", term):
        return re.search(rf"(?<![A-Za-z]){re.escape(term)}(?![A-Za-z])",
                         src, re.I) is not None
    return term in src


def consistency_report(recs: dict, units: dict,
                       glossary: dict[str, str]) -> dict:
    """译文一致性：同文不同译 + 术语未落实。

    这两条是新加的：按 (原文, 位置) 分开翻译之后，同一个 `Back` 在设置页和
    角色面板会得到"返回/背部"，这是正确的；但同一句在同类位置被译成五花八门
    就不是。所以"同文不同译"只报出来给人看，不当错误——真错的那一半，人一眼
    就能挑出来。
    """
    by_src: dict[str, list[dict]] = {}
    for uid, r in recs.items():
        u = units.get(uid)
        if u is None:
            continue
        by_src.setdefault(r["src"], []).append({
            "dst": r["dst"],
            "where": f"{u.file} {u.path}",
            "ctx": u.context,
        })

    variants: list[dict] = []
    for src, items in by_src.items():
        groups: dict[str, dict] = {}
        for it in items:
            key = _norm_cmp(it["dst"])
            g = groups.setdefault(key, {"dst": it["dst"], "where": []})
            g["where"].append(it["where"])
        if len(groups) > 1:
            variants.append({"src": src, "items": list(groups.values())})

    drift: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for uid, r in recs.items():
        u = units.get(uid)
        if u is None:
            continue
        for term, want in (glossary or {}).items():
            if not want or (r["src"], term) in seen:
                continue
            if not _term_in_source(r["src"], term):
                continue
            if want in r["dst"]:
                continue
            seen.add((r["src"], term))
            drift.append({"src": r["src"], "dst": r["dst"], "term": term,
                          "expected": want, "where": f"{u.file} {u.path}"})

    variants.sort(key=lambda v: -len(v["items"]))
    drift.sort(key=lambda d: d["term"])
    return {"variants": variants, "drift": drift}


class Project:
    def __init__(self, game_root: str | Path, work: str | Path,
                 rebind_root: bool = False):
        """rebind_root=True 时以调用方传入的 game_root 为准（界面换目录用）；
        默认沿用 project.json 里的 root，保持命令行从 work 恢复工程的旧行为。
        """
        self.root = Path(game_root).resolve()
        self.work = Path(work).resolve()
        self.sink = None            # 界面接管日志：设成 callable 就不再打印到 stdout
        self.work.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.work / "project.json"
        if self.meta_path.exists():
            meta = self._meta()
            self.root = Path(meta["root"])
            if rebind_root and self.root != Path(game_root).resolve():
                self.root = Path(game_root).resolve()
                meta["root"] = str(self.root)
                self._save_meta(meta)
        else:
            self._save_meta({"root": str(self.root), "created": time.strftime("%F %T")})

    def _meta(self) -> dict:
        try:
            return json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_meta(self, meta: dict) -> None:
        self.meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # ----------------------------------------------------------- extract
    def extract(self, include=DEFAULT_INCLUDE, excludes=()) -> list[Unit]:
        from .encoding import describe, read_text as read_text_detected

        units: list[Unit] = []
        skipped: list[str] = []          # 解析失败：文件命中了适配器但读崩
        skipped_no_adapter: list[str] = []  # 扩展名在 include 内但没有适配器
        file_rows: list[tuple[str, str, int, str]] = []  # (rel, adapter, units, encoding)
        files = 0
        for p in sorted(self.root.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(self.root).parts
            if any(part in SKIP_DIRS for part in rel_parts[:-1]):
                continue
            if not any(p.match(g) for g in include):
                continue
            if any(p.match(g) for g in excludes):
                continue
            adapter = pick(p)
            if adapter is None:
                skipped_no_adapter.append(p.relative_to(self.root).as_posix())
                continue
            rel = p.relative_to(self.root).as_posix()
            try:
                got, _ = adapter.extract(p, rel)
            except Exception as e:                      # 单个文件坏掉不影响整包
                skipped.append(f"{rel}: {type(e).__name__}: {e}")
                continue
            # 识别到的编码写入报告：乱码排查的第一手线索
            enc = ""
            if adapter.name not in ("marshal", "locres", "texture"):
                try:
                    enc = describe(read_text_detected(p))
                except Exception:
                    enc = "编码探测失败"
            file_rows.append((rel, adapter.name, len(got), enc))
            if got:
                files += 1
                units.extend(got)
        save_units(units, self.work / "units.jsonl")
        self._log(f"抽取完成：{files} 个文件，{human(len(units))} 条文本单元")
        for s in skipped[:10]:
            self._log(f"  跳过（解析失败）{s}")
        if len(skipped) > 10:
            self._log(f"  ……另有 {len(skipped) - 10} 条解析失败，详见 extract-report.md")
        if skipped_no_adapter:
            self._log(f"  另有 {len(skipped_no_adapter)} 个文件无对应适配器（详见 extract-report.md）")
        self._write_extract_report(file_rows, skipped, skipped_no_adapter,
                                   len(units))
        return units

    def _write_extract_report(self, file_rows, skipped, skipped_no_adapter,
                              total_units: int) -> None:
        """抽取诊断报告：每个文件的适配器/编码/单元数 + 全部跳过原因。

        这是批量稳定性的可见面：几千个文件里偶尔坏一两个是常态，
        必须让人能一眼定位是哪个文件、什么原因，而不是只在 stdout 闪过。
        """
        lines = [
            "# 抽取诊断报告", "",
            f"- 文本单元总数：{human(total_units)}",
            f"- 成功解析文件：{len(file_rows)}",
            f"- 解析失败文件：{len(skipped)}",
            f"- 无适配器文件：{len(skipped_no_adapter)}", "",
            "## 成功解析的文件", "",
            "| 文件 | 适配器 | 单元数 | 编码 |", "| --- | --- | --- | --- |",
        ]
        for rel, adapter, n_units, enc in file_rows:
            lines.append(f"| `{rel}` | {adapter} | {n_units} | {enc or '—'} |")
        lines += ["", "## 解析失败（未进入补丁，原文件不动）", ""]
        if skipped:
            for s in skipped:
                lines.append(f"- {s}")
        else:
            lines.append("（无）")
        lines += ["", "## 命中的扩展名但没有适配器（已跳过）", ""]
        if skipped_no_adapter:
            for s in skipped_no_adapter[:200]:
                lines.append(f"- `{s}`")
            if len(skipped_no_adapter) > 200:
                lines.append(f"- ……另有 {len(skipped_no_adapter) - 200} 个")
        else:
            lines.append("（无）")
        (self.work / "extract-report.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")

    # ----------------------------------------------------------- translate
    def translate(self, translator, target: str = "zh", source: str = "en",
                  resume: bool = True) -> list[dict]:
        units = load_units(self.work / "units.jsonl")
        if not units:
            raise SystemExit("没有抽取结果，先跑 extract")
        done: dict[str, dict] = {}
        out_path = self.work / "translations.jsonl"
        if not resume and out_path.exists():
            out_path.unlink()          # --fresh 必须先清空，否则新旧结果混在一起
        if resume and out_path.exists():
            for d in _iter_jsonl(out_path):
                done[d["uid"]] = d
            self._log(f"续跑：已有 {human(len(done))} 条结果")

        # 语向变了，旧译文是另一门语言的产物，必须整体作废。
        meta = self._meta()
        stale_lang = (meta.get("source") is not None
                      and (meta.get("source") != source or meta.get("target") != target))
        if stale_lang and done:
            self._log(f"语向变更 {meta.get('source')}→{target}，旧译文全部作废")
            done = {}
        meta["source"], meta["target"] = source, target
        self._save_meta(meta)

        # uid = hash(file|path)：原文改了但位置没变，旧记录仍会命中。
        # 逐条比对 src，变了就重翻，否则补丁会把旧译文写到新原文上。
        changed_src = 0
        for u in units:
            old = done.get(u.uid)
            if old is not None and old.get("src") != u.source:
                done.pop(u.uid, None)
                changed_src += 1
        if changed_src:
            self._log(f"原文变化，{human(changed_src)} 条重新翻译")

        # 按 (原文, 位置) 去重。同文同译是 NMT 的固有性质，重复调用只是浪费
        # 算力；但**同文不同位置必须分开**——`Back` 在设置页是"返回"，在角色
        # 身体部件里是"背部"，合并成一条就必然错一半。
        unit_map = {u.uid: u for u in units}
        ctx_of = {uid: self._context_hint(u) for uid, u in unit_map.items()}
        uniq: dict[tuple[str, str], list[str]] = {}
        for u in units:
            if u.uid in done:
                continue
            uniq.setdefault((u.source, ctx_of[u.uid]), []).append(u.uid)
        keys = list(uniq.keys())
        plain = list(dict.fromkeys(k[0] for k in keys))
        self._log(f"待翻译：{human(len(keys))} 条（原文 {human(len(plain))} 种，"
                  f"{source}→{target}，后端 {translator.describe()}）")

        overrides = self._load_overrides()
        glossary = self._load_glossary()
        # 术语表既是"命中即跳过模型"的捷径，也是给模型的偏置：同一句话里
        # 出现固定术语时，模型按单条翻译容易飘（Aggro→激进、fast travel→
        # 快速移动），把词表按官方 Terminology 模板塞进 system 能压住。
        if glossary and hasattr(translator, "glossary"):
            translator.glossary = dict(glossary)
        hit = 0
        t0 = time.perf_counter()
        results: dict[tuple[str, str], str] = {}
        bs = getattr(translator, "batch_size", 16)
        # 含裸控制字符的字符串（Ruby 的 \x01、NEL 等）多是引擎内部标记，
        # 送模型只会被吃掉，回写还可能破坏运行时，因此一律保持原文。
        verbatim = {s for s in plain if _CTRL.search(s) or "\u2028" in s or "\u2029" in s}
        if verbatim:
            self._log(f"含控制字符/行分隔符，保持原文：{len(verbatim)} 条")
        todo: list[tuple[str, str]] = []
        for k in keys:
            src = k[0]
            if src in verbatim:
                results[k] = src
            elif src in glossary:
                results[k] = glossary[src]
                hit += 1
            else:
                todo.append(k)
        if hit:
            self._log(f"术语表直接命中：{hit} 条，未送模型")
        # 富文本：标签与标签内文字都换成槽位。只换标签不够——模型会把槽位
        # 挪位置（7B 实测把 <color>Burns</color> 的跨度挪到了后面的动词短语，
        # 温度 0/0.2/0.7 都压不住）。
        masks = {k: mask_spans(k[0]) for k in todo}
        masked_n = sum(1 for _m, sp in masks.values() if sp)
        if masked_n:
            self._log(f"富文本标签遮罩：{masked_n} 条")
        # 同组短文本：多义词靠它消歧（Fire + Water/Earth/Ice → 火；
        # Fire + Fire rate/Reload/Ammo → 射击）。只收短文本，按文件索引。
        file_sources: dict[str, list[str]] = {}
        for u in units:
            t = u.source.strip()
            if len(t) > 40 or "\n" in t:
                continue
            lst = file_sources.setdefault(u.file, [])
            if t not in lst:
                lst.append(t)

        # 按上下文分组：同一批里混着"设置页的 Back"和"角色身体的 Back"，
        # 提示词只能给一个提示，模型就会一律取第一个义项。分组让同批同语境，
        # 每批单独把这个位置塞进 system。
        groups: dict[str, list[tuple[str, str]]] = {}
        for k in todo:
            groups.setdefault(k[1], []).append(k)
        if len(groups) > 1:
            named = sum(1 for k in groups if k)
            self._log(f"按上下文分组：{len(groups)} 组（其中 {named} 组带位置提示）")
        raw: dict[tuple[str, str], str] = {}
        ckpt = self.work / "_raw_checkpoint.json"
        if ckpt.is_file():
            try:
                saved = json.loads(ckpt.read_text(encoding="utf-8"))
                for key, val in saved.items():
                    src, _, ctx = key.partition("\u0000")
                    raw[(src, ctx)] = val
                self._log(f"续跑：已有 {human(len(raw))} 条中间结果")
            except Exception:
                raw.clear()
        state = {"done": 0, "ckpt": ckpt}
        groups = {c: [k for k in items if k not in raw]
                  for c, items in groups.items()}
        groups = {c: v for c, v in groups.items() if v}
        for ctx, items in groups.items():
            setter = getattr(translator, "set_context", None)
            if setter is not None:
                setter(ctx)
            sib_setter = getattr(translator, "set_siblings", None)
            if sib_setter is not None:
                files = {unit_map[uid].file for k in items for uid in uniq[k]}
                sibs: list[str] = []
                for f in sorted(files):
                    for t in file_sources.get(f, []):
                        if t not in sibs and t not in {k[0] for k in items}:
                            sibs.append(t)
                sib_setter(sibs[:24])
            self._translate_chunk(translator, items, masks, raw, target, source,
                                  bs, state, t0, len(todo))
        if hasattr(translator, "set_context"):
            translator.set_context("")
        if hasattr(translator, "set_siblings"):
            translator.set_siblings([])

        inner_map = self._translate_inner(translator, masks, target, source, bs)
        unmask_fail = 0
        for k in todo:
            d = raw.get(k, "")
            back = unmask_spans(d, masks[k][1], inner_map) if d else None
            if d and back is None:
                unmask_fail += 1
            # 还原失败时保留模型的原始输出（而不是退回原文）：原文看着
            # "没问题"会把标签丢失藏起来，交给 guard 判成"缺失占位符"
            # 才是可见的，人能去修。
            results[k] = back if back is not None else (d or k[0])

        if unmask_fail:
            self._log(f"标签还原失败、已退回原文：{unmask_fail} 条")

        by_uid = unit_map
        with open(out_path, "a", encoding="utf-8", newline="\n") as f:
            for (src, ctx), uids in uniq.items():
                dst = results.get((src, ctx), src)
                for uid in uids:
                    u = by_uid[uid]
                    if uid in overrides:
                        dst_u = overrides[uid]
                    else:
                        dst_u = dst
                    engine = ("glossary" if u.source in glossary
                              else "verbatim" if u.source in verbatim else "model")
                    v = check(u.source, dst_u, u.max_len, target=target)
                    fixes: list[str] = []
                    if v.severity == "reject":          # 能确定性修复就修，修不好才退原文
                        dst_f, notes = repair(u.source, dst_u)
                        if notes:
                            v2 = check(u.source, dst_f, u.max_len, target=target)
                            if v2.severity != "reject":
                                dst_u, v, fixes = dst_f, v2, notes
                    if engine == "verbatim":
                        # 控制字符是引擎标记，按原文保留是正确结果，不该报“未翻译”
                        v = check(u.source, dst_u, u.max_len, target=target)
                        if v.issues == ["疑似未翻译"]:
                            v.issues, v.severity = [], "ok"
                    rec = {"uid": uid, "file": u.file, "path": u.path,
                           "src": u.source, "dst": dst_u,
                           "engine": engine,
                           "severity": v.severity, "issues": v.issues,
                           "repairs": fixes}
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    done[uid] = rec
        el = time.perf_counter() - t0
        try:
            ckpt.unlink(missing_ok=True)     # 成功了就不该留中间结果
        except Exception:
            pass
        self._log(f"翻译完成：{human(len(done))} 条，用时 {el:.0f}s")
        return list(done.values())

    # ----------------------------------------------------------- validate
    def validate(self) -> dict:
        units = self._units_map()
        recs = self._load_translations()
        # 陈旧记录（上一轮抽取留下、这次已经不存在的单元）不进质检统计
        stale = set(recs) - set(units)
        for uid in stale:
            recs.pop(uid, None)
        sev = Counter(r["severity"] for r in recs.values())
        by_file: dict[str, Counter] = {}
        needs_review: list[dict] = []
        for r in recs.values():
            by_file.setdefault(r["file"], Counter())[r["severity"]] += 1
            if r["severity"] != "ok":
                needs_review.append(r)

        # 同文多键：同一句原文落在不同上下文里，最容易出现误译，单列出来
        src_keys: dict[str, set[str]] = {}
        for u in units.values():
            src_keys.setdefault(u.source, set()).add(u.context)
        ambiguous = {s: c for s, c in src_keys.items() if len(c) > 1}

        cons = consistency_report(recs, units, self._load_glossary())
        untranslated = sum(1 for r in recs.values() if r["src"] == r["dst"])
        unreviewd = sum(1 for r in recs.values() if r.get("repairs"))
        from_glossary = sum(1 for r in recs.values() if r.get("engine") == "glossary")

        # 字体：译文里的字有没有字形可用。这一步不影响 gate，但必须让人看见。
        from .fonts import analyze, report_md as font_md
        try:
            font_result = analyze(self.root, [r["dst"] for r in recs.values()])
            (self.work / "font-report.md").write_text(
                font_md(font_result), encoding="utf-8")
        except Exception as e:                   # 字体库异常不能拖垮质检
            font_result = {"verdict": f"字体检查失败：{type(e).__name__}: {e}",
                           "fonts": [], "chars": 0}
        total = len(units)
        gate_ok = sev.get("reject", 0) == 0 and total > 0
        missing = total - len(recs)
        if missing:
            self._log(f"提示：{human(missing)} 条没有译文，补丁中这些条目保持原文")
        report = {
            "total_units": total,
            "translated": len(recs),
            "missing": missing,
            "ok": sev.get("ok", 0),
            "review": sev.get("review", 0),
            "reject": sev.get("reject", 0),
            "untranslated": untranslated,
            "ambiguous_sources": len(ambiguous),
            "same_source_variants": len(cons["variants"]),
            "glossary_drift": len(cons["drift"]),
            "auto_repaired": unreviewd,
            "from_glossary": from_glossary,
            "files": len(by_file),
            "gate_ok": gate_ok,
            "fonts": font_result,
        }
        (self.work / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        self._write_report_md(report, by_file, needs_review, ambiguous, cons)
        return report

    def _write_report_md(self, report, by_file, needs_review, ambiguous,
                         cons: dict | None = None) -> None:
        w = self.work / "report.md"
        lines = ["# 预翻译质检报告", "",
                 f"- 文本单元：{human(report['total_units'])}",
                 f"- 已产出译文：{human(report['translated'])}",
                 f"- 缺失译文：{human(report.get('missing', 0))}（保持原文）",
                 f"- 通过：{human(report['ok'])}",
                 f"- 需复核：{human(report['review'])}",
                 f"- 拒绝回写：{human(report['reject'])}",
                 f"- 未翻译（等同原文）：{human(report['untranslated'])}",
                 f"- 术语表命中：{human(report['from_glossary'])}",
                 f"- 自动修复：{human(report['auto_repaired'])}",
                 f"- 字体：{report['fonts'].get('verdict', '未检查')}",
                 f"- 同文多上下文：{human(report['ambiguous_sources'])}",
                 f"- 同文不同译：{human(report.get('same_source_variants', 0))}",
                 f"- 术语未落实：{human(report.get('glossary_drift', 0))}",
                 f"- 结论：{'可以打包' if report['gate_ok'] else '存在拒绝项，修完再打包'}", "",
                 "## 按文件", "", "| 文件 | 通过 | 复核 | 拒绝 |", "| --- | --- | --- | --- |"]
        for f, c in sorted(by_file.items(), key=lambda kv: -sum(kv[1].values()))[:40]:
            lines.append(f"| {f} | {c.get('ok', 0)} | {c.get('review', 0)} | {c.get('reject', 0)} |")
        lines += ["", "## 待复核明细（前 50 条）", ""]
        for r in needs_review[:50]:
            lines.append(f"- `{r['file']}` · `{r['path']}` [{r['severity']}] "
                         f"{'；'.join(r['issues'])}\n  - 原：{r['src']}\n  - 译：{r['dst']}")
        if ambiguous:
            gl = self._load_glossary()
            lines += ["", "## 同文多上下文（前 20 条，建议人工确认）", "",
                      "同一个词落在不同位置，译法本该可能不同。带「术语表」标记的"
                      "说明它已被词表固定成一个译名，所有位置都会用它。", ""]
            for s, ctxs in list(ambiguous.items())[:20]:
                mark = f"（术语表：{gl[s]}）" if s in gl else ""
                lines.append(f"- {s!r} → {' / '.join(sorted(ctxs))}{mark}")
        cons = cons or {"variants": [], "drift": []}
        if cons["variants"]:
            lines += ["", "## 同文不同译（前 20 条）", "",
                      "同一句出现在不同位置却译法不同。位置不同本来就可能有不同"
                      "译法（返回/背部），请挑出真错的那半。", ""]
            for v in cons["variants"][:20]:
                lines.append(f"- {v['src']!r}")
                for it in v["items"]:
                    where = "、".join(it["where"][:3])
                    lines.append(f"  - {it['dst']!r} ← {where}")
        if cons["drift"]:
            lines += ["", "## 术语未落实（前 20 条）", "",
                      "原文出现了术语表里的词，但译文没使用指定译名。", ""]
            for d in cons["drift"][:20]:
                lines.append(f"- `{d['term']}` 应译「{d['expected']}」，"
                             f"实际：{d['dst']!r}（{d['where']}）")
        w.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ----------------------------------------------------------- build
    def build(self, allow_fail: bool = False) -> Path:
        units = load_units(self.work / "units.jsonl")
        recs = self._load_translations()
        if not allow_fail:
            bad = [r for r in recs.values() if r["severity"] == "reject"]
            if bad:
                raise SystemExit(f"{len(bad)} 条记录被拒绝回写，先修 overrides 或加 --allow-fail")

        by_file: dict[str, dict[str, str]] = {}
        for u in units:
            r = recs.get(u.uid)
            if not r or r["severity"] == "reject":
                continue                    # 拒绝的保留原文，保证游戏能跑
            by_file.setdefault(u.file, {})[u.path] = r["dst"]

        patch = self.work / "patch"
        if patch.exists():
            shutil.rmtree(patch)
        patch.mkdir(parents=True, exist_ok=True)   # 空补丁也要能写出 manifest
        manifest = []
        for rel, tr in by_file.items():
            src = self.root / rel
            adapter = pick(src)
            if adapter is None:
                continue
            _, doc = adapter.extract(src, rel)
            out = patch / rel
            n = adapter.repack(doc, tr, out)
            manifest.append({"rel": rel, "adapter": adapter.name, "units": n,
                             "sha256_before": sha256(src),
                             "sha256_after": sha256(out)})
        (patch / "manifest.json").write_text(
            json.dumps({"created": time.strftime("%F %T"), "files": manifest},
                       ensure_ascii=False, indent=2), encoding="utf-8")

        zip_path = self.work / f"patch-{time.strftime('%Y%m%d-%H%M')}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for p in patch.rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(patch).as_posix())
        self._log(f"打包完成：{len(manifest)} 个文件 → {zip_path}")
        return zip_path

    # ----------------------------------------------------------- apply / restore
    def apply(self, patch_zip: str | Path, force: bool = False) -> tuple[int, int]:
        patch_zip = Path(patch_zip)
        stage = self.work / "_stage"
        if stage.exists():
            shutil.rmtree(stage)
        with zipfile.ZipFile(patch_zip) as z:
            _safe_extract(z, stage)
        manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
        backup = self.work / "backup"
        written = skipped = 0
        for item in manifest["files"]:
            rel = _safe_rel(item["rel"])
            target = self.root / rel
            source = stage / rel
            if not target.exists():
                self._log(f"  跳过（原文件不存在）：{rel}")
                skipped += 1
                continue
            if not source.is_file():
                self._log(f"  跳过（补丁里缺少文件）：{rel}")
                skipped += 1
                continue
            if not force and sha256(target) != item["sha256_before"]:
                self._log(f"  跳过（哈希不符，疑似游戏已更新）：{rel}")
                skipped += 1
                continue
            bak = backup / rel
            if not bak.exists():                       # 只备份第一次，避免备份被译文覆盖
                bak.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, bak)
            shutil.copy2(source, target)
            written += 1
        self._log(f"回写完成：{written} 个文件，跳过 {skipped} 个（备份在 {backup}）")
        return written, skipped

    def restore(self) -> int:
        backup = self.work / "backup"
        if not backup.exists():
            self._log("没有备份可恢复")
            return 0
        n = 0
        for p in backup.rglob("*"):
            if p.is_file():
                rel = p.relative_to(backup)
                dst = self.root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst)
                n += 1
        self._log(f"已还原 {n} 个文件")
        return n

    # ----------------------------------------------------------- helpers
    def translations(self) -> dict[str, dict]:
        return self._load_translations()

    def _load_translations(self) -> dict[str, dict]:
        p = self.work / "translations.jsonl"
        out: dict[str, dict] = {}
        if p.exists():
            for d in _iter_jsonl(p):
                out[d["uid"]] = d
        return self._apply_overrides(out)

    def _apply_overrides(self, recs: dict[str, dict]) -> dict[str, dict]:
        """人工覆盖在读结果时生效，不必重跑翻译。

        界面里双击改译文只写 overrides.json；validate / build / 表格都走这里，
        保证「改了立刻生效」，也避免旧译文被重新写进补丁。覆盖后重新守门，
        人工修好占位符的记录可以从 reject 变成 ok；没修干净就继续是 reject。

        注意不能按「译文没变就跳过」短路：旧版本守门可能把一条合法译文判成
        reject 并写进了 translations.jsonl，用户只确认一遍原文，也必须重判。
        """
        overrides = self._load_overrides()
        if not overrides or not recs:
            return recs
        for uid, dst in overrides.items():
            r = recs.get(uid)
            if r is None:                  # 上一轮留下的孤立覆盖，忽略即可
                continue
            sev, issues = self.gate(uid, dst)
            changed = r.get("dst") != dst
            if not changed and (r.get("severity"), r.get("issues")) == (sev, issues):
                continue
            r["dst"] = dst
            if changed:
                r["engine"] = "manual"
            r["severity"], r["issues"] = sev, issues
        return recs

    def gate(self, uid: str, dst: str) -> tuple[str, list[str]]:
        """按单元的原文、长度上限和目标语言重新守门，供人工覆盖即时反馈。"""
        u = self._units_map().get(uid)
        target = self._target()
        if u is not None:
            v = check(u.source, dst, u.max_len, target=target)
        else:
            src = ""
            p = self.work / "translations.jsonl"
            if p.exists():
                for d in _iter_jsonl(p):
                    if d.get("uid") == uid:
                        src = d.get("src", "") or ""
                        break
            v = check(src, dst, target=target)
        return v.severity, v.issues

    def _target(self) -> str:
        return (self._meta().get("target") or "zh")

    def _units_map(self) -> dict[str, Unit]:
        """units.jsonl 按 mtime 缓存：人工覆盖逐条触发，不该每次重解整份文件。"""
        p = self.work / "units.jsonl"
        try:
            st = p.stat()
        except OSError:
            self._units_cache = ({}, None)
            return {}
        key = (st.st_mtime_ns, st.st_size)
        cache = getattr(self, "_units_cache", None)
        if cache and cache[1] == key:
            return cache[0]
        units = {u.uid: u for u in load_units(p)}
        self._units_cache = (units, key)
        return units

    # 行号/命令号这类"位置"对模型没有信息量，还会把同一文件的文本拆成几十个
    # 单条上下文组（纯文本的 path 是 L0/L1，不是 line 1）。必须过滤掉，
    # 否则批量被打碎，模型每次都只看到一句，上下文反而更差。
    _USELESS_CTX = re.compile(
        r"(line\s*\d+|[lLcC]\d+|cmd\d+|\d+|[a-z]{1,2})", re.I)

    @classmethod
    def _useful_context(cls, ctx: str) -> str:
        """只留有信息量的位置提示。抽取器对纯文本给的是 "line 7"、对脚本给的是
        "cmd12"，这类对模型毫无帮助，塞进提示词只会占位置。"""
        c = (ctx or "").strip()
        if not c or cls._USELESS_CTX.fullmatch(c):
            return ""
        return c[:160]

    def _context_hint(self, u) -> str:
        """位置提示：文件 + 完整路径。

        只给 `settings/video` 这类两层路径，7B 仍然把角色的 back 译成"返回"；
        带上文件名和完整 key（`data/character.json character.body.parts.back`）
        才能消歧——实测同一批 `Back` 能分出"返回/背部"、`Fire` 分出"开火/火焰"。
        """
        file = (getattr(u, "file", "") or "").replace("\\", "/")
        ctx = (getattr(u, "context", "") or "").strip()
        path = (getattr(u, "path", "") or "").strip()
        # 用抽取器给的 context（同文件相邻 key / 说话人 / 表头）作位置提示，
        # 而不是 path：Ren'Py 的 path 是每块唯一的 id（ep2d1_aef4bb1b），
        # 拿它当键会让每条各成一组，340 条就是 340 次请求。
        if ctx and not self._USELESS_CTX.fullmatch(ctx):
            return self._useful_context(f"{file} {ctx}")
        if path and not self._USELESS_CTX.fullmatch(path):
            return self._useful_context(f"{file} {path}")
        return self._useful_context(file)

    def _ask_batch(self, translator, chunk, payload, target, source,
                   depth: int = 0) -> list[str]:
        """送一批；失败就二分重试，最后才退回原文。

        实测一次 HTTP 500（服务端瞬时错误或单条过长）不该毁掉整轮：
        拆半重试能把问题隔离到那一条，其余照常拿到译文。
        """
        try:
            got = translator.translate_batch(payload, target, source)
            if isinstance(got, (list, tuple)):
                return [g if isinstance(g, str) else "" for g in got]
            return [""] * len(payload)
        except Exception as e:
            if len(payload) > 1 and depth < 3:
                mid = len(payload) // 2
                return (self._ask_batch(translator, chunk[:mid], payload[:mid],
                                        target, source, depth + 1)
                        + self._ask_batch(translator, chunk[mid:], payload[mid:],
                                          target, source, depth + 1))
            self._log(f"  批次失败，退回原文：{type(e).__name__}: {e}")
            return [k[0] for k in chunk]

    def _translate_chunk(self, translator, items: list[tuple[str, str]], masks,
                         raw: dict,
                         target: str, source: str, bs: int, state: dict,
                         t0: float, total: int) -> None:
        """一组同上下文的文本按批送模型，结果写进 raw[原文]（仍是掩码态）。"""
        for i in range(0, len(items), bs):
            chunk = items[i:i + bs]
            payload = [masks[k][0] for k in chunk]
            got = self._ask_batch(translator, chunk, payload, target, source)
            if len(got) != len(chunk):
                # 兜底必须是原文，不能是 (原文, 位置) 元组：之前这里写
                # `list(chunk)`，下游 .strip() 直接 AttributeError，整轮跑挂。
                got = (list(got) + [k[0] for k in chunk])[: len(chunk)]
            for k, d in zip(chunk, got):
                raw[k] = d.strip() if d and d.strip() else ""
            state["done"] += len(chunk)
            ckpt = state.get("ckpt")
            if ckpt and state["done"] % 400 < len(chunk):
                # 全量跑要半小时，中途挂一次就全丢；按批落盘，重跑能接着来
                tmp = ckpt.with_suffix(".tmp")
                tmp.write_text(json.dumps(
                    {f"{k[0]}\u0000{k[1]}": v for k, v in raw.items()},
                    ensure_ascii=False), encoding="utf-8")
                tmp.replace(ckpt)
            if (i // bs) % 10 == 0 or state["done"] >= total:
                el = time.perf_counter() - t0
                rate = state["done"] / el if el > 0.05 else 0
                speed = f"{rate:.1f} 条/秒" if rate else "极快（stub 或全部命中术语表）"
                self._log(f"  {human(state['done'])}/{human(total or 1)}  "
                          f"{speed}  已用 {el:.0f}s")

    def _translate_inner(self, translator, masks, target: str, source: str,
                         bs: int) -> dict[str, str]:
        """第二遍：把标签内文字单独翻一批。

        它们已经从整句里摘成槽位了，必须自己走一次模型；失败就留原文
        （下游 guard 会把它判成"标签内文字未翻译"），不能整条退回。
        """
        texts: list[str] = []
        for _s, (_m, spans) in masks.items():
            for t in inner_texts(spans):
                if t not in texts:
                    texts.append(t)
        if not texts:
            return {}
        out: dict[str, str] = {}
        for i in range(0, len(texts), max(1, bs)):
            part = texts[i:i + max(1, bs)]
            try:
                got = translator.translate_batch(part, target, source)
            except Exception as e:
                self._log(f"  标签内文字批次失败，保持原文：{type(e).__name__}: {e}")
                continue
            for src_t, dst_t in zip(part, got):
                dst_t = (dst_t or "").strip()
                if dst_t and "{{s" not in dst_t:
                    out[src_t] = dst_t
        if out:
            self._log(f"标签内文字单独翻译：{len(out)} 条")
        return out

    def _load_overrides(self) -> dict[str, str]:
        """overrides.json 是用户手改/界面写的，格式可能不干净：坏条目跳过，不拖垮质检。"""
        p = self.work / "overrides.json"
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, str] = {}
        for k, v in data.items():
            dst = v.get("dst") if isinstance(v, dict) else v
            if isinstance(dst, str) and dst.strip():
                out[str(k)] = dst
        return out

    def _load_glossary(self) -> dict[str, str]:
        """术语表：{原文: 译文}，命中即权威，既省算力又堵住短标签误译。"""
        p = self.work / "glossary.json"
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items() if v}

    def _log(self, msg: str) -> None:
        if self.sink is not None:
            try:
                self.sink(msg)
                return
            except Exception:
                pass
        print(msg, flush=True)