"""富文本标签遮罩：翻译前把标签与标签内文字都换成槽位，译完拼回。

为什么必须在工程层做，而不是靠提示词：

    实测 1.8B / 7B 直接看标签时有两种坏法——把 `<color=#ff0000>Burns</color>`
    整段改写成 `{Burns}`（回写即毁文本），或者标签保住了但里面的词不翻。
    加"标签内的文字必须翻译"这条 system 指令，一点没好转。

为什么是"标签 + 内文都换槽位"而不是只换标签：

    只换标签时，模型看到的是 `{{t0}}Burns{{t1}} all enemies …`，它会把两个
    槽位当成可移动的标点——7B 实测把跨度从 "Burns" 挪到了"对所有敌人造成"，
    而且温度 0.0/0.2/0.7 都是 6/6 漂移，改采样压不住。
    把内文也换成槽位之后，模型只能看到
        `{{s0}}{{s1}}{{s2}} all enemies …`
    没有可挪的东西，标签必然落在原位；内文由我们单独翻译后填回槽位。

    代价：整句会缺掉那段话的主语（"对所有敌人造成伤害"），拼上内文译文才是
    完整的"灼烧对所有敌人造成伤害"。对游戏文案常见的"标签包住名词/短语"成立；
    长句中间被标签劈开的情形，读起来会略生硬。
"""
from __future__ import annotations

import re

# 只认"看起来像标签"的东西，避免把 `a < b`、`3 < 5` 这种正文当成标签。
# 属性只接受 `name=value` 成对出现，否则散文里的 "<y and y>" 也会被吞。
_TAG = re.compile(
    r"</?[a-zA-Z!][a-zA-Z0-9_:-]*"
    r"(?:\s*=[^<>]*|\s+[a-zA-Z-]+\s*=\s*[^<>]*)*"
    r"\s*/?>"
    r"|<#[0-9a-fA-F]{3,8}>"
    r"|</>"
    r"|\[/?[a-zA-Z][a-zA-Z0-9_:-]{0,31}(?:=[^\[\]]{0,40})?\]"
)
_NAME = re.compile(r"^[<\[]\s*/?\s*([a-zA-Z][a-zA-Z0-9_:-]*)")


def _name(tag: str) -> str:
    m = _NAME.match(tag)
    return (m.group(1) or "").lower() if m else ""


def _is_close(tag: str) -> bool:
    return tag.startswith("</") or tag.startswith("[/")


def _parts(text: str) -> list[tuple[str, str]]:
    """把文本切成 [("text"|"tag", 原文)]，顺序不变。"""
    out: list[tuple[str, str]] = []
    pos = 0
    for m in _TAG.finditer(text):
        if m.start() > pos:
            out.append(("text", text[pos:m.start()]))
        out.append(("tag", m.group(0)))
        pos = m.end()
    if pos < len(text):
        out.append(("text", text[pos:]))
    return out


def _pairs(parts: list[tuple[str, str]]) -> dict[int, int]:
    """标签配对：开标签下标 → 闭标签下标。同名就近配对，`</>` 配任意开标签。"""
    stack: list[int] = []
    pairs: dict[int, int] = {}
    for i, (kind, raw) in enumerate(parts):
        if kind != "tag":
            continue
        if _is_close(raw):
            want = _name(raw)
            for depth in range(len(stack) - 1, -1, -1):
                o = stack[depth]
                if want == "" or _name(parts[o][1]) == want:
                    pairs[o] = i
                    del stack[depth:]
                    break
        elif not raw.endswith("/>"):
            stack.append(i)
    return pairs


def mask_spans(text: str) -> tuple[str, list[tuple[str, str]]]:
    """返回 (遮罩文本, 槽位表)。槽位 = ("tag", 标签原文) / ("inner", 内文原文)。

    成对标签展开成三个槽位：开标签、内文、闭标签。内文里若还含标签（嵌套），
    它只由 kind=="inner" 且不含标签的片段送去翻译——纯标签的内文会被
    `inner_texts` 过滤掉。
    """
    parts = _parts(text)
    pairs = _pairs(parts)
    spans: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    while i < len(parts):
        kind, raw = parts[i]
        if kind == "tag":
            buf.append("{{s%d}}" % len(spans))
            spans.append(("tag", raw))
            if i in pairs:
                close = pairs[i]
                inner_parts = parts[i + 1:close]
                # 嵌套标签：不在这里展开，让内层自己在下一轮变成独立槽位。
                # 否则内层内容会被整段吞掉（<b><i>X</i></b> 只剩两个槽位）。
                if any(k == "tag" for k, _t in inner_parts):
                    i += 1
                    continue
                inner = "".join(t for _k, t in inner_parts)
                if inner:
                    buf.append("{{s%d}}" % len(spans))
                    spans.append(("inner", inner))
                buf.append("{{s%d}}" % len(spans))
                spans.append(("tag", parts[close][1]))
                i = close + 1
                continue
        else:
            buf.append(raw)
        i += 1
    return "".join(buf), spans


def unmask_spans(text: str, spans: list[tuple[str, str]],
                 inner: dict[str, str] | None = None) -> str | None:
    """填回槽位。任何对不上就返回 None，由调用方退回。

    校验三件事：每个槽位都在、各出现一次、没有越界的多余槽位。模型偶尔会
    吃掉 `{{s0}}` 或多写一个，拼回去就是错位标签，宁可不收。
    """
    out = text or ""
    for i, (kind, raw) in enumerate(spans):
        slot = "{{s%d}}" % i
        if out.count(slot) != 1:
            return None
        val = raw
        if kind == "inner" and inner:
            val = inner.get(raw, raw)
        out = out.replace(slot, val)
    if "{{s" in out:
        return None
    return out


def inner_texts(spans: list[tuple[str, str]]) -> list[str]:
    """需要单独翻译的内文：去重、跳过纯符号/纯数字（`[E]`、`+10`、`---`）。"""
    seen: list[str] = []
    for kind, raw in spans:
        if kind != "inner":
            continue
        t = raw.strip()
        if not t or t in seen:
            continue
        if re.fullmatch(r"[\W\d_]+", t):
            continue
        seen.append(t)
    return seen
