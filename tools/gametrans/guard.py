"""回写前的守门层：占位符、控制字符、长度、语种。

这一层是预翻译和实时 OCR 最大的区别。实时模式下译文错了顶多难看，
文件模式下译文错了会改坏数据、让游戏崩在加载阶段，所以宁可退回原文。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# 按“必须原样出现”的世界观收集。顺序无关，最终只比较多重集合。
# 重要：所有分组必须是非捕获组 (?:...)。_MASTER.findall 直接取 group(0)，
# 一旦混入捕获组，findall 只回传该分组内容，多重集合比对就会出错。
# 新增格式只追加、不改动既有规则，保证老工程的判定完全不变。
TOKEN_PATTERNS = [
    # ---- 既有规则（保持原样，确保历史工程判定稳定）----
    r"\{[^{}\n]{0,48}\}",                    # {0} {playerName} {Var[1]}
    r"%(?:\d+\$)?[-+ 0#]*\d*(?:\.\d+)?[sdiflxXeg@]",  # printf（全非捕获组，否则 findall 只回传分组）
    r"</?[A-Za-z][A-Za-z0-9:_-]{0,24}(?:[=\s][^<>\n]{0,40})?/?>",  # <color=#fff> <b> </i>
    r"(?<!\[)\[/?[A-Za-z_][A-Za-z0-9_ =:,.]{0,48}\]",  # [b] [name] [wave]
    # 前面多一个 `[` 说明是 Ren'Py 的字面量转义（`[[JAMMED B]` 表示文本
    # "[JAMMED B]"），不是插值变量，不能当占位符比对。
    r"\\[nrt\"'\\0]",                         # 转义序列
    r"&[A-Za-z#][A-Za-z0-9]{0,7};",           # HTML 实体
    r"\$\{[^{}\n]{0,48}\}",                   # ${var}
    r"#[A-Za-z_][A-Za-z0-9_]{0,24}#",         # #var#
    r"__[A-Z0-9_]{2,24}__",                   # __TOKEN__
    r"<[A-Z0-9_]{2,24}>",                     # <TOKEN>
    # ---- 扩展规则（覆盖更多引擎的字符串插值语法）----
    # Java/C# MessageFormat 的位置参数 {0} 已被首条覆盖；下面补的是
    # gettext/Python 命名插值、mustache、ERB、Ruby 插值与 Unicode 转义。
    r"%\([A-Za-z_][A-Za-z0-9_]{0,32}\)(?:[-+ 0#]*\d*(?:\.\d+)?[sdiflxXeg@])?",  # %(name)s —— gettext/PO 常见
    r"\{\{[^{}\n]{1,48}\}\}",                 # {{name}} —— mustache/handlebars/Vue
    r"<%[=\-]?[^<>\n]{0,48}%>",               # <%= name %> —— ERB 模板
    r"#\{[^{}\n]{1,48}\}",                    # #{name} —— Ruby 插值
    r"\\u\{[0-9A-Fa-f]{1,8}\}",               # \u{1F600} —— Ruby/JS 码点转义
    r"\\u[0-9A-Fa-f]{4}",                     # \u4F60 —— JS/JSON 转义
    r"\\U[0-9A-Fa-f]{8}",                     # \U0001F600 —— Python 宽转义
    r"\\x[0-9A-Fa-f]{2}",                     # \x41 —— 十六进制转义
    r"%[1-9]\d*\$",                           # %1$ %2$ —— position printf 前导（与 \d+\$ 互补）
]

_MASTER = re.compile("|".join(f"(?:{p})" for p in TOKEN_PATTERNS))
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
KANA = re.compile(r"[\u3040-\u30ff]")
HANGUL = re.compile(r"[\uac00-\ud7af]")
CYRILLIC = re.compile(r"[\u0400-\u04ff]")
ASCII_LETTER = re.compile(r"[A-Za-z]")
# 引擎内部标记：这些字符串本来就不送模型，也不该被判“未翻译”
_INTERNAL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
PRINTF_PCT = re.compile(r"%(?![sdiflxXeg@]|\d+\$)")   # 疑似被吞掉的格式化符
DEGENERATE = re.compile(r"(.{1,6}?)\1{3,}")           # 同一片段连续重复 4 次以上
# 成对标签，用来比"标签里的可见文字翻了没"
_TAG_PAIR = re.compile(
    r"<([a-zA-Z][\w:-]*)(?:\s*=[^<>]*|\s[^<>]*)?>(.*?)</\1\s*>", re.S)

# 目标语言 → 该语言应有的文字。check() 的语种合理性按它判断，
# 不能默认“目标一定是中文”，否则俄/日/韩译文全是误报。
TARGET_SCRIPT = {
    "ja": KANA, "ko": HANGUL, "ru": CYRILLIC, "zh": CJK,
}
LATIN_TARGETS = {"en", "fr", "de", "es", "it", "pt"}


def _degenerate(s: str) -> bool:
    """先剥掉占位符再判重复，否则 #ff0000 里的四个 0 会被误判成退化。

    重复片段带空白（"word word word"、"的 的 的"）在长文本里是正常措辞，
    不能当退化；小模型的典型退化是紧贴着的汉字/短词循环（打打打、项目项目）。
    """
    core = _MASTER.sub("", s)
    for m in DEGENERATE.finditer(core):
        frag = m.group(1)
        if re.fullmatch(r"[\W\d_]+", frag) or any(ch.isspace() for ch in frag):
            continue
        if CJK.search(frag) or len(frag) >= 2:
            return True
    return False


def _looks_untranslated(src: str, dst: str, target: str) -> bool:
    """同语回填不一定是错：只有“该有的目标文字一个都没有”才算。"""
    if src == dst and _INTERNAL.search(src):
        return False                      # 控制字符串按原文保留，是设计行为
    lang = (target or "zh").lower().split("-")[0]
    if lang in LATIN_TARGETS:
        # 拉丁语系无法靠字符集区分，改为比较归一化后的文本
        def norm(s: str) -> str:
            return re.sub(r"[\W_]+", "", s.lower())

        return bool(ASCII_LETTER.search(src)) and len(src) > 3 and norm(dst) == norm(src)
    script = TARGET_SCRIPT.get(lang)
    if script is None:                    # 未知语向维持旧规则，保证兼容
        return bool(ASCII_LETTER.search(src)) and not CJK.search(dst)
    if script is CJK:
        return (bool(ASCII_LETTER.search(src)) and not CJK.search(dst)
                and not KANA.search(dst) and not HANGUL.search(dst))
    return bool(src.strip()) and not script.search(dst)


@dataclass
class Verdict:
    ok: bool
    issues: list[str] = field(default_factory=list)
    severity: str = "ok"      # ok / review / reject

    def as_dict(self) -> dict:
        return {"ok": self.ok, "issues": self.issues, "severity": self.severity}


def tokens(s: str) -> list[str]:
    return sorted(_MASTER.findall(s))


def _multiset(s: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in _MASTER.findall(s):
        out[t] = out.get(t, 0) + 1
    return out


def shape(s: str) -> tuple[str, str, int]:
    """前导空白、尾随空白、换行数。很多格式靠这些做排版，不能随手丢。"""
    lead = s[: len(s) - len(s.lstrip())]
    tail = s[len(s.rstrip()):] if s.strip() else ""
    return lead, tail, s.count("\n")


def is_translatable(s: str) -> bool:
    """判断一个字符串是否值得送进翻译。宁可漏，不要误伤配置值。"""
    t = s.strip()
    if len(t) < 2:
        return False
    # 日文的假名、韩文、西里尔都不在 CJK 区里：只看汉字会把
    # なつまじょ! / はじめる / つづきから 这类纯假名菜单项判成"不用翻"。
    if not (ASCII_LETTER.search(t) or CJK.search(t) or KANA.search(t)
            or HANGUL.search(t) or CYRILLIC.search(t)):
        return False
    if t.startswith(("http://", "https://", "res://", "file://")):
        return False
    if re.fullmatch(r"[A-Za-z0-9_./\\:+-]{1,64}", t) and ("/" in t or "\\" in t):
        return False                     # 资源路径
    if "_" in t and re.fullmatch(r"[A-Za-z0-9_]+", t):
        return False                     # BGM_BATTLE_01 这类常量名
    # 短 token 只在"像标识符"时排除：全大写（HP / OK）或含数字（v1.2）。
    # 不能用长度一刀切，否则 Quit / Cast / Item 这些最关键的 UI 标签会被漏掉。
    if len(t) <= 8 and re.fullmatch(r"[A-Za-z0-9.\-]+", t) and not CJK.search(t):
        if t.isupper() or re.search(r"\d", t):
            return False
    return True


def _tag_inner_untouched(src: str, dst: str, target: str) -> list[str]:
    """找出"标签保住了、但标签里的可见词原样没翻"的片段。

    典型来源是遮罩翻译：`<color=#ff0000>Burns</color>` 遮成
    `{{t0}}Burns{{t1}}` 之后，小模型偶尔会跳过单词直接翻整句，拼回去就剩
    一个英文词夹在彩色字里。占位符多重集是干净的、长度也正常，只有这条能抓。
    只报"与原文完全相同"的片段，品牌名这类本来就该保持原文的不会被误伤。
    """
    if target in LATIN_TARGETS:
        return []
    a = [m.group(2).strip() for m in _TAG_PAIR.finditer(src)]
    b = [m.group(2).strip() for m in _TAG_PAIR.finditer(dst)]
    if len(a) != len(b):
        return []            # 结构都变了，占位符检查已经会拒
    return [x for x, y in zip(a, b)
            if x and x == y and ASCII_LETTER.search(x)]


def check(src: str, dst: str, max_len: int | None = None,
          target_cjk_ratio: float = 0.15, target: str = "zh") -> Verdict:
    """守门判定。target 只影响“是否疑似未翻译”的字符集规则，默认 zh 兼容旧调用。
    target_cjk_ratio 保留旧签名，不再参与判定。
    """
    issues: list[str] = []
    severity = "ok"

    if not dst or not dst.strip():
        return Verdict(False, ["译文为空"], "reject")

    # 1) 占位符多重集必须完全一致：少一个会崩，多一个会显示成乱码
    a, b = _multiset(src), _multiset(dst)
    missing = {k: a[k] - b.get(k, 0) for k in a if a[k] > b.get(k, 0)}
    extra = {k: b[k] - a.get(k, 0) for k in b if b[k] > a.get(k, 0)}
    for k, n in missing.items():
        issues.append(f"缺失占位符 {k!r}×{n}")
    for k, n in extra.items():
        issues.append(f"多出占位符 {k!r}×{n}")
    if missing or extra:
        severity = "reject"

    # 2) 首尾空白与换行数
    ls, ts, ns = shape(src)
    ld, td, nd = shape(dst)
    # 中文/日文/韩文不用词间空格，源串的首尾空格多是排版残留。实测 Ren'Py
    # 的 1.1 万条里 5,969 条被这条判成 review，全是误报——目标语言是 CJK 时不查。
    cjk_target = (target or "").lower().startswith(("zh", "ja", "ko"))
    if not cjk_target:
        if ls and not ld:
            issues.append("丢失前导空白")
            severity = max(severity, "review", key=_rank)
        if ts and not td:
            issues.append("丢失尾随空白")
            severity = max(severity, "review", key=_rank)
    if ns != nd and ns > 0:
        issues.append(f"换行数变化 {ns}→{nd}")
        severity = max(severity, "review", key=_rank)

    # 3) 长度：定长缓冲区的硬约束
    if max_len is not None and len(dst) > max_len:
        issues.append(f"超长 {len(dst)}/{max_len}")
        severity = max(severity, "reject", key=_rank)

    # 4) 语言合理性：按目标语言该有的字符集判断，不默认目标是中文
    if len(dst) > 3 and _looks_untranslated(src, dst, target):
        issues.append("疑似未翻译")
        severity = max(severity, "review", key=_rank)
    if PRINTF_PCT.search(dst) and not PRINTF_PCT.search(src):
        issues.append("出现可疑的孤立 %")
        severity = max(severity, "review", key=_rank)

    # 退化重复：小模型在短 UI 标签上极容易陷入 "打打打打打打"、
    # "选项选项选项"。这类输出长度合法、占位符也不缺，只能靠周期性检测抓。
    if _degenerate(dst):
        issues.append("译文重复退化")
        severity = "reject"

    # 5) 长度合理性：超过原文 4 倍基本是跑飞了
    if ASCII_LETTER.search(src) and len(dst) > max(12, len(src) * 4):
        issues.append(f"译文异常膨胀 {len(src)}→{len(dst)}")
        severity = max(severity, "review", key=_rank)

    # 6) 标签内残留原文：<color=#f00>Burns</color> 里那个 Burns
    stuck = _tag_inner_untouched(src, dst, target)
    if stuck:
        issues.append("标签内文字未翻译：" + "、".join(f"{s!r}" for s in stuck[:3]))
        severity = max(severity, "review", key=_rank)

    return Verdict(severity == "ok", issues, severity)


def repair(src: str, dst: str) -> tuple[str, list[str]]:
    """只做零语义风险的确定性修复：把模型吞掉的结束标签补回去。

    小模型经常保留 <color=#f00> 却丢掉 </color>，这属于纯格式问题，
    补回去不会改变语义，比整套退回原文划算得多。占位符缺失绝不自动补，
    因为补在哪、补几个都没有依据，只能退原文。
    """
    a, b = _multiset(src), _multiset(dst)
    need = {k: a[k] - b.get(k, 0) for k in a if a[k] > b.get(k, 0)}
    extra = [k for k in b if b[k] > a.get(k, 0)]
    if not need or extra:
        return dst, []
    if not all(m.startswith("</") for m in need):
        return dst, []
    # 按源文件出现顺序倒序追加，保证嵌套闭合正确；缺几个补几个，
    # 不能因为源里同名标签出现多次就多补（否则译文会多出闭合标签）。
    remaining = dict(need)
    order = []
    for t in _MASTER.findall(src):
        if remaining.get(t, 0) > 0:
            order.append(t)
            remaining[t] -= 1
    if not order:
        return dst, []
    body = dst.rstrip()
    tail = dst[len(body):]
    note = "".join(reversed(order))
    return body + note + tail, [f"补回结束标签 {note}"]


_RANK = {"ok": 0, "review": 1, "reject": 2}


def _rank(s: str) -> int:
    return _RANK.get(s, 0)