"""翻译后端：离线批量推理。和实时链路共用同一批模型，只是去掉了节流。

三种后端：
  local  走 transE 已装好的本地模型（ONNX 或 llama-server GGUF）
  openai 走任意 OpenAI 兼容接口
  stub   只回显，用于验证抽取/回写/校验三段是否跑通，不出网不加载模型

两个后端用的提示词都源自"专业游戏本地化"这个设定，但摆法不同，原因是实测：
  openai 走 JSON 数组、按数量校验，指令放 system 没问题；
  local  走 llama-server 的逐行协议，指令必须留在 system——照官方单条模板
         塞进 user 侧，模型会把指令本身当成待译文本照抄回来。
细节见 `_local_system_prompt` 的说明。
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


def _lang_name(code: str, fallback: str) -> str:
    return LANG_NAMES.get((code or "").lower().split("-")[0], fallback)


def _prompt_for(source: str, target: str) -> str:
    """提示词跟随界面选择的语向；默认仍是英→中，旧调用行为不变。

    措辞按混元模型卡的《翻译任务指令示例》Default Translation 模板：
    "将以下文本翻译为 {target_lang}，注意只需要输出翻译后的结果，不要额外
    解释"。模型卡的训练数据就是这种指令形态，自造措辞会白白丢掉那部分
    "指令遵循类错误 -40%" 的收益。
    """
    src = _lang_name(source, "英文")
    dst = _lang_name(target, "简体中文")
    return (
        f"你是专业游戏本地化译者，把{src}游戏文本译成{dst}。"
        "严格保留所有占位符（如 {0}、%s、<color=#fff>、[name]、\\n）、"
        "首尾空白与换行结构。只输出译文，不加解释，不加引号。"
        # 实测模型会把"严格保留空白"过度应用：中文译文里给数字两侧补空格
        # （"120 金币"）。这不是保留原文空白，是自己加了新的。
        "中文译文不要在中英文或数字之间插入多余空格。"
    )


SYSTEM_PROMPT = _prompt_for("en", "zh")


def _local_system_prompt(source: str, target: str,
                         glossary: dict[str, str] | None = None) -> str:
    """离线批量用的 system。措辞是实测选出来的，不是照抄模型卡。

    模型卡《翻译任务指令示例》给的是单条形态：
        "将以下文本翻译为{target_lang}，注意只需要输出翻译后的结果，
          不要额外解释：\\n\\n{单条文本}"
    实测套到"多行批量"上两种摆法都坏（12 条游戏文本，1.8B-Q4）：
      - 放 user 侧（严格官方形态）：模型把指令照抄回来，12 行输出全是
        "行数要求：…"，而且慢到 3.3s；
      - 放 system 但用官方措辞：`Back` 直接不翻（原文返回）。
    所以必须保留"翻译引擎"的角色陈述和逐行数量约束——那是模型见过大量
    批量翻译样本之后才有的行为，官方单条模板没覆盖。

    术语块则按官方 Terminology 模板的写法（"X 翻译成 Y"）。实测有效：
    `Aggro reset` → "仇恨值重置"（原"激进重置"是错译）、`fast travel` →
    "快速传送"（原"快速移动"），耗时 586ms vs 592ms，没有代价。
    """
    src = _lang_name(source, "英文")
    dst = _lang_name(target, "简体中文")
    parts = [
        f"你是专业游戏本地化译者，把{src}游戏文本译成{dst}。",
        "严格保留所有占位符（如 {0}、%s、<color=#fff>、[name]、\\n）、"
        "首尾空白与换行结构。只输出译文，不加解释，不加引号。",
        # 实测模型会把"严格保留空白"过度应用：中文译文里给数字两侧补空格
        # （"120 金币"）。这不是保留原文空白，是自己加了新的。
        "中文译文不要在中英文或数字之间插入多余空格。",
        # llama_server 靠"输出行数 == 输入行数"做位置对齐，这句不能省。
        "输入几行就输出几行，顺序不变，不加编号，不合并也不拆分。",
        # 富文本在送模型之前已被 markup.mask_spans 换成 {{sN}}：标签和内文
        # 都是槽位，内文由第二遍单独翻。模型没有可挪的东西，标签才不会漂移
        # （只换标签时 7B 会把跨度从 Burns 挪到后面的动词短语）。
        "形如 {{s0}} 的标记是原文的结构占位，必须原样保留，"
        "数量与位置不变，不要改写成别的形式，也不要翻译标记本身。",
    ]
    if glossary:
        pairs = "\n".join(f"{k} 翻译成 {v}" for k, v in glossary.items())
        parts.append(f"参考下面的翻译：\n{pairs}")
    return "\n".join(parts)


class Translator:
    name = "base"
    batch_size = 16

    def set_context(self, context: str = "") -> None:
        """给这一批文本一个上下文提示（文件位置/说话人/表头）。不支持的后端忽略。

        实测价值：同一个 `Back`，在 `ui/settings` 下该译"返回"，在角色身体
        部件里该译"背部"；`Fire` 在武器里是"开火"，在篝火里是"火焰"。
        不带上下文时模型一律给第一个义项，两个都错。
        """
        return None

    def set_siblings(self, siblings: list[str]) -> None:
        """同一文件/同一组的其他短文本，用来判断多义词。不支持的后端忽略。

        实测：`Fire` 与 Water/Earth/Ice 同组 → "火"，与 Fire rate/Reload/Ammo
        同组 → "射击"；`Back` 与 Chest/Helmet/Gloves 同组 → "背部"。
        这是官方 Structured Data 2「背景信息」模板的形态。
        """
        return None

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
    # 术语表：project 抽词之后会塞进来，用于给模型做术语偏置（官方 Terminology
    # 模板的写法）。词表太大会挤掉正文，所以只取前 MAX_TERMS 条。
    MAX_TERMS = 40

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
        self.glossary: dict[str, str] = {}
        self.context = ""
        self.siblings: tuple[str, ...] = ()
        # 只有 GGUF 有 prompt 的概念；OPUS-MT 这类 NMT 不吃指令，硬传会走到
        # load_local 的报错分支，所以按 runtime 决定传不传。
        kw = ({"system_prompt": _local_system_prompt("en", target)}
              if spec.runtime == "llama_server" else {})
        self.engine = load_local(spec, **kw)
        self._prompt_key = ("en", target, 0, "", ())

    def set_context(self, context: str = "") -> None:
        self.context = (context or "").strip()[:160]

    def set_siblings(self, siblings: list[str]) -> None:
        self.siblings = tuple((s or "").strip()[:40] for s in (siblings or []))[:24]

    def _use_prompt(self, source: str, target: str) -> None:
        """语向或术语表变了就重拼提示词。

        - 语向写死 en→zh 会让日文/韩文文本被当成英文处理；
        - 术语表是抽词后才有内容的，构造时还是空的。
        """
        terms = dict(list(self.glossary.items())[: self.MAX_TERMS])
        key = ((source or "en").lower(), (target or "zh").lower(),
               len(terms), self.context, self.siblings)
        if key == self._prompt_key or not hasattr(self.engine, "system_prompt"):
            return
        prompt = _local_system_prompt(key[0], key[1], terms)
        if self.context:
            prompt += f"\n这些文本来自游戏文件位置：{self.context}。"
        if self.siblings:
            prompt += ("\n【同组其他文本】" + "、".join(self.siblings)
                       + "\n请结合同组文本判断词义。")
        self.engine.system_prompt = prompt
        self._prompt_key = key

    def translate_batch(self, texts: list[str], target: str = "zh",
                        source: str = "en") -> list[str]:
        self._use_prompt(source, target)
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