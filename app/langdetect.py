"""轻量语种判定：Unicode 字符集占比 + 拉丁停用词，零新依赖。

只回答"这段文字主体是什么语"，供服务层路由：
同语回填 / NLLB 源语 token / 定向模型不匹配时保留原文。
不做概率模型识别：屏幕文本短、混排多，字符集判据足够且可解释。
"""
from __future__ import annotations

import re

_KANA = re.compile("[぀-ヿ]")
_HANG = re.compile("[가-힯-ᇿ]")
_CJK = re.compile("[㐀-䶿一-鿿豈-﫿]")
_CYR = re.compile("[Ѐ-ӿ]")
_LAT = re.compile("[A-Za-zÀ-ɏ]")
_WS = re.compile(r"\s")

# 拉丁 script 内部再分：停用词命中 >=2 才判，避免英语句子误判
_STOP = {
    "fr": ("le", "la", "les", "des", "une", "est", "et", "pour", "dans", "avec", "sur", "qui"),
    "de": ("der", "die", "das", "und", "ist", "nicht", "mit", "für", "auf", "ein", "eine"),
    "es": ("el", "los", "las", "es", "y", "en", "por", "para", "con", "un", "una"),
}


def detect(text: str) -> str:
    """返回 zh/ja/ko/ru/fr/de/es/en；判不出返回空串（交给配置语向）。"""
    t = text.strip()
    if not t:
        return ""
    visible = len(_WS.sub("", t)) or 1
    kana = len(_KANA.findall(t))
    hang = len(_HANG.findall(t))
    cjk = len(_CJK.findall(t))
    cyr = len(_CYR.findall(t))
    lat = len(_LAT.findall(t))

    if kana / visible > 0.08 or (kana and cjk and kana / visible > 0.02):
        return "ja"          # 有假名即日语（汉字+假名混排）
    if hang / visible > 0.08:
        return "ko"
    if cjk / visible > 0.3:
        return "zh"
    if cyr / visible > 0.3:
        return "ru"
    if lat / visible > 0.5:
        low = " " + re.sub("[^a-zà-ÿ]+", " ", t.lower()) + " "
        for lang, words in _STOP.items():
            if sum(1 for w in words if f" {w} " in low) >= 2:
                return lang
        return "en"
    return ""