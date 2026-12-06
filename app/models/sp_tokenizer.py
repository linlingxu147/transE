"""Marian 分词。

优先用 tokenizer.json（Unigram + WhitespaceSplit + Metaspace），
这是 Xenova 导出 ONNX 时用的那套，逐词切分，必须对齐否则译文会乱。

Xenova 导出的文件里 normalizer 是 {"type":"Precompiled","precompiled_charsmap":null}，
新版 tokenizers 的 Rust 侧解析 null 会直接 panic，所以加载前把该字段置空。

回退路径：sentencepiece + vocab.json（逐词切分，与上面对齐）。
"""
from __future__ import annotations

import json
from pathlib import Path


class MarianTokenizer:
    def __init__(self, model_dir: Path):
        self._fast = None
        self._sp_src = None
        self._sp_tgt = None
        self.vocab: dict[str, int] = {}
        self.inv: dict[int, str] = {}

        tj_path = model_dir / "tokenizer.json"
        if tj_path.is_file():
            try:
                from tokenizers import Tokenizer
                raw = json.loads(tj_path.read_text("utf-8"))
                norm = raw.get("normalizer")
                if isinstance(norm, dict) and norm.get("precompiled_charsmap") is None:
                    raw["normalizer"] = None
                self._fast = Tokenizer.from_str(json.dumps(raw))
            except Exception:
                self._fast = None

        vpath = model_dir / "vocab.json"
        if vpath.is_file():
            self.vocab = json.loads(vpath.read_text("utf-8"))
        elif tj_path.is_file():
            # NLLB / M2M100 没有 vocab.json，词表在 tokenizer.json 里
            raw = json.loads(tj_path.read_text("utf-8"))
            mv = raw.get("model", {}).get("vocab")
            if isinstance(mv, dict):
                self.vocab = dict(mv)
            elif isinstance(mv, list):
                self.vocab = {t[0]: i for i, t in enumerate(mv)}
            for t in raw.get("added_tokens", []) or []:
                if "content" in t and "id" in t:
                    self.vocab[t["content"]] = int(t["id"])
        if self.vocab:
            self.inv = {i: t for t, i in self.vocab.items()}

        if self._fast is None:
            import sentencepiece as spm
            self._sp_src = spm.SentencePieceProcessor(
                model_file=str(model_dir / "source.spm"))
            tgt = model_dir / "target.spm"
            self._sp_tgt = spm.SentencePieceProcessor(
                model_file=str(tgt if tgt.is_file() else model_dir / "source.spm"))

    def token_id(self, token: str) -> int | None:
        v = self.vocab.get(token)
        return int(v) if v is not None else None

    @property
    def backend(self) -> str:
        return "tokenizers" if self._fast is not None else "sentencepiece"

    def encode(self, text: str, eos_id: int = 0) -> list[int]:
        if self._fast is not None:
            # post_processor 通常已补 </s>，再追加会变成双 eos，
            # 短输入会被带偏（"Language"→"语言语言语言"）。
            ids = list(self._fast.encode(text).ids)
            if not ids:
                ids = [self.vocab.get("<unk>", 1)]
            if ids[-1] != eos_id:
                ids.append(eos_id)
            return ids
        # 逐词切分，对齐 WhitespaceSplit + Metaspace 的行为
        unk = self.vocab.get("<unk>", 1)
        ids: list[int] = []
        for word in text.split():
            for piece in self._sp_src.encode(word, out_type=str):
                ids.append(self.vocab.get(piece, unk))
        if not ids:
            ids = [unk]
        return ids + [eos_id]

    def decode(self, ids: list[int]) -> str:
        skip = {None, "</s>", "<pad>", "<unk>", "<s>"}
        clean = [int(i) for i in ids if self.inv.get(int(i)) not in skip]
        if not clean:
            return ""
        if self._fast is not None:
            return self._fast.decode(clean, skip_special_tokens=True).strip()
        pieces = [self.inv[i] for i in clean if i in self.inv]
        return self._sp_tgt.decode(pieces).strip()
