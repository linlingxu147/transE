"""本地 seq2seq ONNX 推理（MarianMT / NLLB-M2M100）。

encoder.onnx + decoder_merged.onnx，合并版解码器带 KV cache，
逐 token 生成时不用重算整段。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np

from .registry import ModelSpec

# NLLB / M2M100 靠语言码控制方向；Marian 是单向模型，不需要
NLLB_LANG = {
    "zh": "zho_Hans", "zh-hant": "zho_Hant", "en": "eng_Latn",
    "ja": "jpn_Jpan", "ko": "kor_Hang", "ru": "rus_Cyrl",
    "fr": "fra_Latn", "de": "deu_Latn", "es": "spa_Latn",
}

# 一批最多几行：批越大解码器每步越贵，超过这个数收益就转负，而且
# 实时链路一次可能送几十段进来，不封顶会一口气吃掉几百 MB 激活。
MAX_BATCH = 8


class MarianOnnxTranslator:
    name = "local-nmt"

    def __init__(self, spec: ModelSpec, intra_threads: int = 4):
        import onnxruntime as ort

        if not spec.installed:
            raise FileNotFoundError(f"模型未安装：{spec.id}")

        d = spec.dir
        self.spec = spec
        self.name = f"local:{spec.id}"
        cfg = json.loads((d / "config.json").read_text("utf-8"))
        self.is_nllb = "M2M100" in " ".join(cfg.get("architectures", []))
        self.eos = int(cfg.get("eos_token_id", 0))
        self.pad = int(cfg.get("pad_token_id", 65000))
        self.start = int(cfg.get("decoder_start_token_id", self.pad))
        self.d_model = int(cfg.get("d_model", 512))
        gen = {}
        gp = d / "generation_config.json"
        if gp.is_file():
            gen = json.loads(gp.read_text("utf-8"))
        self.max_new = min(int(gen.get("max_length", 128)), 128)
        self.banned = {self.pad}
        for seq in gen.get("bad_words_ids", []) or []:
            if len(seq) == 1:
                self.banned.add(int(seq[0]))
        self.num_layers = int(cfg.get("decoder_layers", 6))
        self.num_heads = int(cfg.get("decoder_attention_heads", 8))
        self.head_dim = self.d_model // self.num_heads

        from .sp_tokenizer import MarianTokenizer
        self.tokenizer = MarianTokenizer(d)
        self._forced_bos: dict[str, int] = {}
        if self.is_nllb:
            for lang, code in NLLB_LANG.items():
                tid = self.tokenizer.token_id(code)
                if tid is not None:
                    self._forced_bos[lang] = tid

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = intra_threads
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._enc = ort.InferenceSession(str(d / "encoder.onnx"), opts,
                                         providers=["CPUExecutionProvider"])
        self._dec = ort.InferenceSession(str(d / "decoder.onnx"), opts,
                                         providers=["CPUExecutionProvider"])
        self._lock = threading.Lock()
        self.last_ms = 0.0

        self._enc_inputs = {i.name for i in self._enc.get_inputs()}
        self._dec_inputs = {i.name for i in self._dec.get_inputs()}
        self._dec_outputs = [o.name for o in self._dec.get_outputs()]
        self._cache_names = [n for n in self._dec_outputs if n.startswith("present")]

    # ------------------------------------------------------------------
    def _empty_cache(self, batch: int) -> dict:
        feed = {}
        shape = (batch, self.num_heads, 0, self.head_dim)
        for layer in range(self.num_layers):
            for kind in ("decoder", "encoder"):
                for part in ("key", "value"):
                    name = f"past_key_values.{layer}.{kind}.{part}"
                    if name in self._dec_inputs:
                        feed[name] = np.zeros(shape, dtype=np.float32)
        return feed

    def _encode(self, ids: np.ndarray, mask: np.ndarray):
        feed = {}
        if "input_ids" in self._enc_inputs:
            feed["input_ids"] = ids
        if "attention_mask" in self._enc_inputs:
            feed["attention_mask"] = mask
        out = self._enc.run(None, feed)
        return out[0]

    def _greedy(self, enc_hidden: np.ndarray, mask: np.ndarray, max_new: int,
                forced_bos: int | None = None) -> list[int]:
        batch = enc_hidden.shape[0]
        feed = self._empty_cache(batch)
        feed["encoder_attention_mask"] = mask
        if "encoder_hidden_states" in self._dec_inputs:
            feed["encoder_hidden_states"] = enc_hidden
        cur = np.full((batch, 1), self.start, dtype=np.int64)
        produced: list[int] = []
        use_cache = "use_cache_branch" in self._dec_inputs

        for step in range(max_new):
            feed["input_ids"] = cur
            if use_cache:
                feed["use_cache_branch"] = np.array([step > 0], dtype=bool)
            outs = self._dec.run(None, feed)
            logits = outs[0][0, -1]
            # NLLB 第一个生成 token 必须是目标语言码
            if step == 0 and forced_bos is not None:
                nxt = int(forced_bos)
            else:
                for b in self.banned:
                    if 0 <= b < logits.shape[0]:
                        logits[b] = -np.inf
                nxt = int(np.argmax(logits))
            produced.append(nxt)
            if nxt == self.eos:
                break
            for i, name in enumerate(self._dec_outputs):
                if not name.startswith("present"):
                    continue
                # encoder KV 只在首步（无 cache 分支）真正计算。
                # cache 分支返回的 present.*.encoder.* 是无效占位张量，
                # 形状会塌成 (0, heads, 1, head_dim)，回灌进去下一步必崩。
                if step > 0 and ".encoder." in name:
                    continue
                past = name.replace("present", "past_key_values", 1)
                if past in self._dec_inputs:
                    feed[past] = outs[i]
            cur = np.array([[nxt]], dtype=np.int64)
        return produced

    def _greedy_batch(self, enc_hidden: np.ndarray, mask: np.ndarray, max_new: int,
                      forced_bos: int | None = None) -> list[list[int]]:
        """多行一起解码：编码器一次吃整批，解码器每步出一整批。

        逐行解码时每行都要把 decoder 的调度开销再走一遍；一批 10 行就是 10 倍。
        批起来之后总步数只取最长那行，短行提前结束就停在 EOS 上陪跑。
        """
        batch = enc_hidden.shape[0]
        feed = self._empty_cache(batch)
        feed["encoder_attention_mask"] = mask
        if "encoder_hidden_states" in self._dec_inputs:
            feed["encoder_hidden_states"] = enc_hidden
        cur = np.full((batch, 1), self.start, dtype=np.int64)
        produced: list[list[int]] = [[] for _ in range(batch)]
        done = [False] * batch
        use_cache = "use_cache_branch" in self._dec_inputs

        for step in range(max_new):
            feed["input_ids"] = cur
            if use_cache:
                feed["use_cache_branch"] = np.array([step > 0], dtype=bool)
            outs = self._dec.run(None, feed)
            logits = outs[0][:, -1, :]
            if step == 0 and forced_bos is not None:
                nxt = np.full((batch,), forced_bos, dtype=np.int64)
            else:
                for b in self.banned:
                    if 0 <= b < logits.shape[1]:
                        logits[:, b] = -np.inf
                nxt = np.argmax(logits, axis=1).astype(np.int64)
            for i in range(batch):
                if done[i]:
                    continue
                tok = int(nxt[i])
                if tok == self.eos:
                    done[i] = True
                else:
                    produced[i].append(tok)
            if all(done):
                break
            for i, name in enumerate(self._dec_outputs):
                if not name.startswith("present"):
                    continue
                if step > 0 and ".encoder." in name:
                    continue
                past = name.replace("present", "past_key_values", 1)
                if past in self._dec_inputs:
                    feed[past] = outs[i]
            cur = nxt.reshape(-1, 1)
        return produced

    # ------------------------------------------------------------------
    def translate(self, texts: list[str], target: str = "zh",
                  source: str = "en") -> list[str]:
        import time
        if not texts:
            return []
        t0 = time.perf_counter()
        forced = self._forced_bos.get(target) if self.is_nllb else None
        # NLLB  encoder 输入需以源语 token 开头；Marian 定向模型忽略 source
        src_tid = self._forced_bos.get(source) if self.is_nllb else None
        out: list[str] = []
        with self._lock:
            for start in range(0, len(texts), MAX_BATCH):
                chunk = texts[start:start + MAX_BATCH]
                if len(chunk) == 1:
                    ids_list = self.tokenizer.encode(chunk[0], self.eos)
                    if src_tid is not None:
                        ids_list = [src_tid] + ids_list
                    ids = np.array([ids_list], dtype=np.int64)
                    mask = np.ones_like(ids, dtype=np.int64)
                    hidden = self._encode(ids, mask)
                    cap = min(self.max_new, int(len(ids_list) * 2.2) + 12)
                    tokens = self._greedy(hidden, mask, cap, forced)
                    out.append(self.tokenizer.decode(tokens))
                    continue
                seqs: list[list[int]] = []
                for text in chunk:
                    ids_list = self.tokenizer.encode(text, self.eos)
                    if src_tid is not None:
                        ids_list = [src_tid] + ids_list
                    seqs.append(ids_list)
                longest = max(len(s) for s in seqs)
                # 译文长度跟源文强相关，给个上限：模型偶尔不吐 EOS 会一直
                # 解码到 max_new（128 步），一行就能拖出 2 秒多。
                cap = min(self.max_new, int(longest * 2.2) + 12)
                ids = np.full((len(seqs), longest), self.pad, dtype=np.int64)
                mask = np.zeros_like(ids)
                for i, s in enumerate(seqs):
                    ids[i, :len(s)] = s
                    mask[i, :len(s)] = 1
                hidden = self._encode(ids, mask)
                for tokens in self._greedy_batch(hidden, mask, cap, forced):
                    out.append(self.tokenizer.decode(tokens))
        self.last_ms = (time.perf_counter() - t0) * 1000
        return out

    def warmup(self) -> None:
        try:
            self.translate(["Settings"], "zh")
        except Exception:
            pass


def load_local(spec: ModelSpec) -> MarianOnnxTranslator:
    t = MarianOnnxTranslator(spec)
    t.warmup()
    return t
