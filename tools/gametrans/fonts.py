"""字体层：译文有没有字形可用，缺了怎么补。

预翻译最常见的翻车不是译错，而是译对了却显示成方块。这一层做三件事：
1. 找到游戏真正在用的字体文件（RPG Maker MV/MZ 的 www/fonts + gamefont.css、
   Unity 的 StreamingAssets、Godot 项目里的 ttf/otf）。
2. 用译文的字符集去比对字体的 cmap，精确报出缺哪些字。
3. 按最小改动修复：Web 游戏补 CSS 回退链；独立字体用系统中文字体子集替换。

只依赖 fontTools，不做运行时渲染，所以可以在打包前离线判断。
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

FONT_EXTS = {".ttf", ".otf", ".ttc", ".woff", ".woff2"}

# 常见中文字体，按“覆盖优先”排序。ttc 需要指定 face 序号。
CJK_CANDIDATES = [
    (r"C:\Windows\Fonts\msyh.ttc", 0),        # 微软雅黑
    (r"C:\Windows\Fonts\Deng.ttf", None),     # 等线
    (r"C:\Windows\Fonts\simhei.ttf", None),   # 黑体
    (r"C:\Windows\Fonts\simsun.ttc", 0),      # 宋体
]

# 3500 常用字里的代表样本：判断一个字体“能不能显示中文”够用了
_PROBE = ("的一是了我不人在他有这个上们来到时大地为子中你说生国年着就那和要"
          "她出也得里后自以会家可下而过天去能对小多然于心学么之都好看起发当没"
          "成只如事把还用第样道想作种开美总从无情己面最女但现前些所同日手又行"
          "意动方期它头经长儿回位分爱老因很给名法间斯知世什两次使身者被高已亲"
          "其进此话常与活正感见明问力理尔点文几定本公特做外孩相西果走将月十实"
          "向声车全信重三机工物气每并别真打太新比才便夫再书部水像眼等体却加电"
          "主界门利海受听表德少克代员许先口由死安写性马光白或住难望教命花结乐")

CSS_FACE = re.compile(r"@font-face\s*\{[^}]*\}", re.I | re.S)
CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", re.I)
CSS_FAMILY = re.compile(r"font-family\s*:\s*([^;}]+)", re.I)


@dataclass
class FontInfo:
    path: Path
    kind: str                       # webfont / standalone
    family: str = ""
    faces: int = 1
    codepoints: set[int] = field(default_factory=set)
    error: str = ""

    @property
    def ext(self) -> str:
        return self.path.suffix.lower()

    def covers(self, ch: str) -> bool:
        return ord(ch) in self.codepoints

    def missing(self, chars: set[str]) -> list[str]:
        return sorted(c for c in chars if ord(c) not in self.codepoints)


def system_cjk_font() -> tuple[Path, int | None] | None:
    for p, num in CJK_CANDIDATES:
        if Path(p).is_file():
            return Path(p), num
    return None


def _open(path: Path, number: int | None = None):
    from fontTools.ttLib import TTFont
    kwargs = {}
    if number is not None:
        kwargs["fontNumber"] = number
    return TTFont(str(path), **kwargs)


def charset(path: Path, number: int | None = None) -> set[int]:
    font = _open(path, number)
    try:
        cmap = font.getBestCmap() or {}
        return set(cmap.keys())
    finally:
        font.close()


def _css_fonts(root: Path) -> list[tuple[Path, str]]:
    """从 gamefont.css 里读出 (字体文件, 家族名)。RPG Maker MV/MZ 的主战场。"""
    out: list[tuple[Path, str]] = []
    for css in root.rglob("*.css"):
        try:
            text = css.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "@font-face" not in text.lower():
            continue
        for block in CSS_FACE.findall(text):
            m_url = CSS_URL.search(block)
            if not m_url:
                continue
            family = ""
            m_fam = CSS_FAMILY.search(block)
            if m_fam:
                family = m_fam.group(1).strip().strip("'\"")
            target = (css.parent / m_url.group(1)).resolve()
            if target.is_file() and target.suffix.lower() in FONT_EXTS:
                out.append((target, family))
    return out


def scan(root: Path, exclude: tuple[str, ...] = ("backup", "patch", ".git")) -> list[FontInfo]:
    root = Path(root)
    seen: dict[Path, FontInfo] = {}
    for path, family in _css_fonts(root):
        seen[path] = FontInfo(path=path, kind="webfont", family=family)
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in FONT_EXTS:
            continue
        if any(part in exclude for part in p.relative_to(root).parts[:-1]):
            continue
        if p in seen:
            continue
        # StreamingAssets / 项目内散落的字体，通常被引擎直接引用
        seen[p] = FontInfo(path=p, kind="standalone")

    out = list(seen.values())
    for info in out:
        try:
            info.codepoints = charset(info.path)
            info.faces = 1
        except Exception as e:                    # ttc 需要 face 序号
            try:
                info.codepoints = charset(info.path, 0)
            except Exception:
                info.error = f"{type(e).__name__}: {e}"
    return out


def used_chars(texts) -> set[str]:
    """译文里所有非空白字符。按字符而不是按字去重，天然只统计真正用到的。"""
    chars: set[str] = set()
    for t in texts:
        for ch in t:
            if not ch.isspace():
                chars.add(ch)
    return chars


def analyze(root: Path, texts) -> dict:
    chars = used_chars(texts)
    fonts = scan(root)
    items = []
    for f in fonts:
        if f.error:
            items.append({"path": str(f.path), "kind": f.kind, "family": f.family,
                          "error": f.error})
            continue
        miss = f.missing(chars)
        probe_miss = f.missing(set(_PROBE))
        items.append({
            "path": str(f.path), "kind": f.kind, "family": f.family,
            "glyphs": len(f.codepoints),
            "missing": len(miss),
            "missing_sample": "".join(miss[:40]),
            "probe_missing": len(probe_miss),
            "cjk_ok": len(probe_miss) == 0,
            "verdict": "ok" if not miss else ("无法显示中文" if len(probe_miss) > 200
                                              else "缺字"),
        })
    cjk = system_cjk_font()
    return {"fonts": items, "chars": len(chars),
            "system_cjk": str(cjk[0]) if cjk else "",
            "verdict": _verdict(items)}


def _verdict(items: list[dict]) -> str:
    if not items:
        return "没有找到字体文件：多数 RPG Maker XP/VX/Ace 用系统字体，通常无需处理"
    if any(i.get("missing") for i in items):
        return "存在缺字字体，建议补 CSS 回退或替换字体"
    return "所有字体都能覆盖译文"


def fix_css(root: Path, fallback: str = "Microsoft YaHei") -> int:
    """给“使用游戏字体”的规则补系统字体回退链。

    注意不能改 @font-face 里的 font-family：那是给字体起名字的描述符，
    写成列表会让整条 @font-face 失效。要改的是真正使用该家族的样式规则。
    """
    n = 0
    for css in Path(root).rglob("*.css"):
        try:
            text = css.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        faces = list(CSS_FACE.finditer(text))
        if not faces:
            continue
        families = set()
        for m in faces:
            fam = CSS_FAMILY.search(m.group(0))
            if fam:
                families.add(fam.group(1).strip().strip("'\""))
        if not families:
            continue
        spans = [(m.start(), m.end()) for m in faces]

        def outside(pos: int) -> bool:
            return not any(a <= pos < b for a, b in spans)

        def repl(m: re.Match) -> str:
            if not outside(m.start()) or fallback in m.group(2):
                return m.group(0)
            names = [x.strip().strip("'\"") for x in m.group(2).split(",")]
            if not any(x in families for x in names):
                return m.group(0)
            return f"{m.group(1)}{m.group(2)}, '{fallback}', sans-serif"

        new = re.sub(r"(font-family\s*:\s*)([^;}]+)", repl, text, flags=re.I)
        if new != text:
            css.write_text(new, encoding="utf-8")
            n += 1
    return n


def replace_font(font: FontInfo, chars: set[str], backup: bool = True,
                 source: tuple[Path, int | None] | None = None) -> str:
    """用系统中文子集替换游戏字体，保留原文件名与容器格式。

    只保留译文真正用到的字符 + ASCII，体积通常从十几 MB 降到几百 KB。
    """
    from fontTools import subset

    src, num = source or system_cjk_font() or (None, None)
    if src is None:
        raise RuntimeError("找不到可用的系统中文字体")
    if font.ext == ".ttc":
        raise RuntimeError("ttc 无法原地替换，请在引擎配置里改字体")

    opts = subset.Options()
    opts.layout_features = ["*"]
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    opts.recalc_bounds = True
    opts.drop_tables += ["DSIG"]

    f = _open(src, num)
    try:
        sub = subset.Subsetter(options=opts)
        text = "".join(sorted(chars)) + "".join(chr(c) for c in range(0x20, 0x7F))
        text += "，。！？；：、“”‘’（）《》…—·"
        sub.populate(text=text)
        sub.subset(f)
        f.flavor = {"woff": "woff", "woff2": "woff2"}.get(font.ext.lstrip("."))
        if backup:
            bak = font.path.with_suffix(font.path.suffix + ".orig")
            if not bak.exists():
                shutil.copy2(font.path, bak)
        f.save(str(font.path))
    finally:
        f.close()
    return f"已用 {src.name} 子集替换 · 覆盖 {len(chars)} 种译文字符"


def report_md(result: dict) -> str:
    lines = ["# 字体覆盖报告", "",
             f"- 译文用到的字符：{result['chars']}",
             f"- 系统中文字体：{result['system_cjk'] or '未找到'}",
             f"- 结论：{result['verdict']}", ""]
    if not result["fonts"]:
        return "\n".join(lines) + "\n"
    lines += ["| 字体 | 类型 | 字形数 | 缺字 | 判断 |", "| --- | --- | --- | --- | --- |"]
    for f in result["fonts"]:
        name = Path(f["path"]).name
        if f.get("error"):
            lines.append(f"| {name} | {f['kind']} | - | - | 解析失败：{f['error']} |")
        else:
            lines.append(f"| {name} | {f['kind']} | {f['glyphs']} | {f['missing']} | {f['verdict']} |")
    bad = [f for f in result["fonts"] if f.get("missing")]
    if bad:
        lines += ["", "## 缺字明细", ""]
        for f in bad:
            lines.append(f"- `{f['path']}`")
            lines.append(f"  - 缺 {f['missing']} 个：{f['missing_sample']}")
    return "\n".join(lines) + "\n"