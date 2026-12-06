"""翻译后端：离线批量推理。和实时链路共用同一批模型，只是去掉了节流。

三种后端：
  local  走 transE 已装好的本地模型（ONNX 或 llama-server GGUF）
  openai 走任意 OpenAI 兼容接口
  stub   只回显，用于验证抽取/回写/校验三段是否跑通，不出网不加载模型
"""
from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path

LANG_NAMES = {
    "zh": "简体中文", "en": "英文", "ja": "日文", "ko": "韩文",
    "ru": "俄文", "fr": "法文", "de": "德文", "es": "西班牙文",
}


def _prompt_for(source: str, target: str) -> str:
    """提示词跟随界面选择的语向；默认仍是英→中，旧调用行为不变。"""
    src = LANG_NAMES.get((source or "en").lower().split("-")[0], source or "英文")
    dst = LANG_NAMES.get((target or "zh").lower().split("-")[0], target or "简体中文")
    return (
        f"你是专业游戏本地化译者，把{src}游戏文本译成{dst}。"
        "严格保留所有占位符（如 {0}、%s、<color=#fff>、[name]、\\n）、"
        "首尾空白与换行结构。只输出译文，不加解释，不加引号。"
    )


SYSTEM_PROMPT = _prompt_for("en", "zh")


class Translator:
    name = "base"
    batch_size = 16

    def translate_batch(self, texts: list[str], target: str = "zh",
                        source: str = "en") -> list[str]:
        raise NotImplementedError

    def describe(self) -> str:
        return self.name


class StubTranslator(Translator):
    name = "stub"
    batch_size = 32

    def translate_batch(self, texts: list[str], target: str = "zh",
                        source: str = "en") -> list[str]:
        return [f"[译]{t}" for t in texts]


@dataclass
class OpenAITranslator(Translator):
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    name = "openai"
    batch_size = 20

    def translate_batch(self, texts: list[str], target: str = "zh",
                        source: str = "en") -> list[str]:
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": _prompt_for(source, target)
                 + f"\n源语言：{source}；目标语言：{target}。"},
                {"role": "user", "content": json.dumps(
                    [{"i": i, "s": t} for i, t in enumerate(texts)], ensure_ascii=False)},
            ],
        }
        req = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        content = re.sub(r"^```(?:json)?|```$", "", content, flags=re.M).strip()
        try:
            arr = json.loads(content)
            if isinstance(arr, list) and len(arr) == len(texts):
                return [str(x) for x in arr]
        except json.JSONDecodeError:
            pass
        # 兜底：按 "1. 译文" 逐行切，数量对不上就整批退回原文
        lines = [re.sub(r"^\s*\d+[.、)]\s*", "", ln) for ln in content.splitlines() if ln.strip()]
        return lines if len(lines) == len(texts) else list(texts)


class LocalTranslator(Translator):
    name = "local"
    batch_size = 16

    def __init__(self, model_id: str, target: str = "zh"):
        import sys
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from app.models import by_id, installed_nmt, load_local

        spec = by_id(model_id)
        if spec is None:
            have = ", ".join(s.id for s in installed_nmt()) or "无"
            raise SystemExit(f"模型 {model_id!r} 未登记。已安装可用：{have}")
        if not spec.installed:
            raise SystemExit(f"模型 {spec.id} 文件不全，请先在 transE 里下载")
        self.spec = spec
        self.engine = load_local(spec)

    def translate_batch(self, texts: list[str], target: str = "zh",
                        source: str = "en") -> list[str]:
        try:
            return self.engine.translate(texts, target, source)
        except TypeError:
            return self.engine.translate(texts, target)

    def describe(self) -> str:
        return f"local:{self.spec.id}"


def build(kind: str, cfg: dict | None = None, model_id: str | None = None) -> Translator:
    cfg = cfg or {}
    if kind == "stub":
        return StubTranslator()
    if kind == "openai":
        return OpenAITranslator(
            base_url=cfg.get("base_url", "https://api.openai.com/v1"),
            api_key=cfg.get("api_key", ""),
            model=cfg.get("model", "gpt-4o-mini"),
        )
    if kind == "local":
        return LocalTranslator(model_id or cfg.get("local_model", "hymt3-1.8b-q4"))
    raise SystemExit(f"未知后端 {kind!r}，可选 stub / openai / local")