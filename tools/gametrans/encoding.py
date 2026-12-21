"""文本编码探测与保留：让非 UTF-8 的老游戏也能抽得出、回得去。

游戏界的文本编码是一片雷区：RPG Maker XP/VX 的日文是 cp932(Shift-JIS)，
国产老游戏常见 GBK/GB18030，欧美老游戏是 cp1252/latin-1，现代引擎多是
UTF-8（有无 BOM 又各不同）。原先所有文本适配器一律 `utf-8-sig` 读取、
`utf-8` 写回——遇到 cp932 轻则整文件跳过，重则把能读的字节改坏。

本模块做两件事：
1. `read_text()` 按 BOM + 严格解码 + 启发式打分挑出最可能的编码；
2. 把探测结果（codec / BOM / 换行风格）随句柄带回调写，回写时**原样保留**，
   使补丁文件与原文件只在译文处不同，字节级差异最小。

设计取舍：
- UTF-8 严格解码通过就直接用，绝不多猜——绝大多数现代游戏走这条快路，
  行为与旧的 `utf-8-sig` 完全一致（无 BOM 时字节不变）。
- 有 BOM 时以 BOM 为准，UTF-16 的字节序也从 BOM 判定，避免大小端猜错。
- utf-8/utf-16 之外才进入打分：候选按常见度排序，逐字节严格解码，
  用「控制字符/替换字符占比 + 常见词形命中」打分，取最高者。
  打分只为选编码，不改变任何文本，选错也只会落到 latin-1（无损往返）。
- latin-1 是最后兜底：任意字节都能解码、也能原样编码回去，保证不丢字节。

本模块不依赖第三方库，可独立使用。
"""
from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from pathlib import Path

# 有 BOM 时优先采用，顺序不能乱：UTF-32 LE 的前两字节与 UTF-16 LE 相同。
_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)

# 无 BOM 时的候选，按游戏文本的常见度排序。latin-1 永远成功，放最后兜底。
_CANDIDATES: tuple[str, ...] = (
    "utf-8", "cp932", "gb18030", "big5", "cp1252", "latin-1",
)

# 打分用的良性信号：多字节编码解出的自然语言里这些占比高。
_GOOD_WORDS = re.compile(
    r"the|and|you|は|です|ます|する|した|の|を|に|はじめる|つづき|設定|"
    r"的|了|在|是|不|游戏|菜单|开始|确|认|取|消|セーブ|ロード|クエスト",
    re.I,
)
_BAD_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")


@dataclass
class TextFile:
    """一次读取的结果：文本 + 回写所需的编码信息。"""
    text: str
    codec: str                       # 写回用的 codec（不含 BOM 语义，如 utf-8 / cp932）
    bom: bytes = b""                 # 需要原样写回的 BOM
    eol: str = "\n"                  # 主换行风格

    def encode(self, text: str | None = None) -> bytes:
        """按原编码 + 原 BOM 序列化，用于回写。

        目标语言用字超出原编码（典型：cp932 日文游戏翻成中文，
        "译" 字 cp932 无法表示）时，原编码根本写不出译文。此时不能让整个
        补丁崩掉，自动升级到 UTF-8 并加 BOM（给引擎一个识别线索）。
        这是文件模式的固有限制——真正要正确显示得改游戏引擎的字库读取，
        我们至少保证「补丁产出、原文保留、问题可见」，而不是中途抛异常。
        """
        body = self.text if text is None else text
        try:
            return self.bom + body.encode(self.codec)
        except UnicodeEncodeError:
            # 升级为 UTF-8 + BOM；去掉原 BOM 避免残留冲突
            return codecs.BOM_UTF8 + body.encode("utf-8")


def _score(text: str) -> float:
    """给解码结果打分，越高越像自然语言文本。"""
    if not text:
        return 0.0
    sample = text[:8192]
    good = len(_GOOD_WORDS.findall(sample))
    bad = len(_BAD_CHAR.findall(sample))
    # 常见词形是强信号；控制字符是强反信号。除一下长度避免长文件天然占优。
    return (good * 8.0 - bad * 12.0) / max(1, len(sample)) * 100.0


def detect(raw: bytes) -> TextFile:
    """探测 bytes 的编码，返回保留原信息的 TextFile。"""
    # 1) BOM 优先，直接确定编码与字节序
    for bom, codec in _BOMS:
        if raw.startswith(bom):
            body = raw[len(bom):]
            # 统一用「不含 BOM 语义」的明确编解码器处理 body，BOM 单独存到
            # tf.bom 并在 encode() 时加回。关键：绝不能用 "utf-16"/"utf-32"
            # 这类会自动带 BOM 的 codec，否则回写会变成双 BOM。
            plain = {
                "utf-8-sig": "utf-8",
                "utf-16": "utf-16-le" if bom == codecs.BOM_UTF16_LE else "utf-16-be",
                "utf-32": "utf-32-le" if bom == codecs.BOM_UTF32_LE else "utf-32-be",
            }.get(codec, codec)
            try:
                text = body.decode(plain)
            except UnicodeDecodeError:
                text = body.decode(plain, "replace")
            return TextFile(text, plain, bom, _eol(text))

    # 2) UTF-8 严格解码通过就采用（行为对齐旧的 utf-8-sig 读取）
    try:
        text = raw.decode("utf-8")
        return TextFile(text, "utf-8", b"", _eol(text))
    except UnicodeDecodeError:
        pass

    # 3) 候选逐一严格解码 + 打分，选最像自然语言的
    best: TextFile | None = None
    best_score = float("-inf")
    for codec in _CANDIDATES:
        try:
            text = raw.decode(codec)
        except (UnicodeDecodeError, LookupError):
            continue
        sc = _score(text)
        # 平分时保留先出现的候选（更常见者优先）
        if sc > best_score:
            best, best_score = TextFile(text, codec, b"", _eol(text)), sc
    if best is not None:
        return best

    # 4) 理论到不了这里（latin-1 永远成功），保底不抛异常
    text = raw.decode("utf-8", "replace")
    return TextFile(text, "utf-8", b"", _eol(text))


def read_text(path: str | Path) -> TextFile:
    """读文件并探测编码。"""
    return detect(Path(path).read_bytes())


def write_text(path: str | Path, tf: TextFile, text: str | None = None) -> None:
    """用 TextFile 里保留的编码 + BOM 回写。调用方负责建父目录。"""
    Path(path).write_bytes(tf.encode(text))


def _eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def describe(tf: TextFile) -> str:
    """给日志用的人类可读编码描述。"""
    label = "UTF-8 with BOM" if tf.bom == codecs.BOM_UTF8 else tf.codec.upper()
    return f"{label} ({'CRLF' if tf.eol == '\r\n' else 'LF'})"
