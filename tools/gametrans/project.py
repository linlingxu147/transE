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
from .units import Unit, load_units, save_units

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "backup", "patch"}
DEFAULT_INCLUDE = ("*.json", "*.csv", "*.tsv", "*.txt", "*.strings", "*.lang",
                   "*.rxdata", "*.rvdata", "*.rvdata2", "*.locres")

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
        units: list[Unit] = []
        skipped: list[str] = []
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
                continue
            rel = p.relative_to(self.root).as_posix()
            try:
                got, _ = adapter.extract(p, rel)
            except Exception as e:                      # 单个文件坏掉不影响整包
                skipped.append(f"{rel}: {type(e).__name__}: {e}")
                continue
            if got:
                files += 1
                units.extend(got)
        save_units(units, self.work / "units.jsonl")
        self._log(f"抽取完成：{files} 个文件，{human(len(units))} 条文本单元")
        for s in skipped[:10]:
            self._log(f"  跳过 {s}")
        return units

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

        # 按源文去重再翻译。同文同译是 NMT 的固有性质，重复调用只是浪费算力；
        # 同文不同义靠 overrides 逐条覆盖，并在 validate 里单独列出待复核。
        uniq: dict[str, list[str]] = {}
        for u in units:
            if u.uid in done:
                continue
            uniq.setdefault(u.source, []).append(u.uid)
        sources = list(uniq.keys())
        self._log(f"待翻译：{human(len(sources))} 条去重后文本"
                  f"（{source}→{target}，后端 {translator.describe()}）")

        overrides = self._load_overrides()
        glossary = self._load_glossary()
        hit = 0
        t0 = time.perf_counter()
        results: dict[str, str] = {}
        bs = getattr(translator, "batch_size", 16)
        # 含裸控制字符的字符串（Ruby 的 \x01、NEL 等）多是引擎内部标记，
        # 送模型只会被吃掉，回写还可能破坏运行时，因此一律保持原文。
        verbatim = {s for s in sources if _CTRL.search(s) or "\u2028" in s or "\u2029" in s}
        for s in verbatim:
            results[s] = s
        if verbatim:
            self._log(f"含控制字符/行分隔符，保持原文：{len(verbatim)} 条")
        todo = [s for s in sources if s not in glossary and s not in verbatim]
        for s in sources:
            if s in glossary:
                results[s] = glossary[s]
                hit += 1
        if hit:
            self._log(f"术语表直接命中：{hit} 条，未送模型")
        for i in range(0, len(todo), bs):
            chunk = todo[i:i + bs]
            try:
                got = translator.translate_batch(chunk, target, source)
            except Exception as e:
                self._log(f"  批次 {i // bs} 失败，本批退回原文：{type(e).__name__}: {e}")
                got = list(chunk)
            if len(got) != len(chunk):
                got = (list(got) + list(chunk))[: len(chunk)]
            for s, d in zip(chunk, got):
                results[s] = d.strip() if d and d.strip() else s
            if (i // bs) % 10 == 0 or i + bs >= len(sources):
                done_n = min(i + bs, len(todo))
                el = time.perf_counter() - t0
                rate = done_n / el if el > 0.05 else 0
                speed = f"{rate:.1f} 条/秒" if rate else "极快（stub 或全部命中术语表）"
                self._log(f"  {human(done_n)}/{human(len(todo) or 1)}  "
                          f"{speed}  已用 {el:.0f}s")

        by_uid = {u.uid: u for u in units}
        with open(out_path, "a", encoding="utf-8", newline="\n") as f:
            for src, uids in uniq.items():
                dst = results.get(src, src)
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
            "auto_repaired": unreviewd,
            "from_glossary": from_glossary,
            "files": len(by_file),
            "gate_ok": gate_ok,
            "fonts": font_result,
        }
        (self.work / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        self._write_report_md(report, by_file, needs_review, ambiguous)
        return report

    def _write_report_md(self, report, by_file, needs_review, ambiguous) -> None:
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
                 f"- 结论：{'可以打包' if report['gate_ok'] else '存在拒绝项，修完再打包'}", "",
                 "## 按文件", "", "| 文件 | 通过 | 复核 | 拒绝 |", "| --- | --- | --- | --- |"]
        for f, c in sorted(by_file.items(), key=lambda kv: -sum(kv[1].values()))[:40]:
            lines.append(f"| {f} | {c.get('ok', 0)} | {c.get('review', 0)} | {c.get('reject', 0)} |")
        lines += ["", "## 待复核明细（前 50 条）", ""]
        for r in needs_review[:50]:
            lines.append(f"- `{r['file']}` · `{r['path']}` [{r['severity']}] "
                         f"{'；'.join(r['issues'])}\n  - 原：{r['src']}\n  - 译：{r['dst']}")
        if ambiguous:
            lines += ["", "## 同文多上下文（前 20 条，建议人工确认）", ""]
            for s, ctxs in list(ambiguous.items())[:20]:
                lines.append(f"- {s!r} → {' / '.join(sorted(ctxs))}")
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