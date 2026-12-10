"""模型注册表：声明有哪些本地模型可下载、各自多大、跑什么运行时。

只允许这里声明的来源。ONNX 可以携带自定义 op，等价于可执行内容，
所以不接受用户填任意 URL。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os

MIRROR = "https://hf-mirror.com"

# 模型页的分组。顺序就是页面上的顺序：翻译在最前，因为它最常换。
# 元组是 (kind, 中文标题, 一句说明, 英文小标)，模型页的左侧目录和分组标题
# 都从这里长出来，界面不硬编码类别。
CATEGORIES: list[tuple[str, str, str, str]] = [
    ("nmt", "翻译模型", "屏幕取词和语音译文都从这里挑。专用双语模型快，多语模型准。",
     "TRANSLATE"),
    ("doc", "文档理解", "把 PDF 与图片还原成带版面的段落；扫描件不必先自己 OCR。",
     "DOCUMENT"),
    ("asr", "语音识别", "把麦克风或系统声音转成文字。模型越大越准，也越慢。",
     "SPEECH TO TEXT"),
    ("spk", "说话人识别", "分开游戏语音里的不同队友，并锁定你要对话的那个人。",
     "SPEAKER"),
    ("ocr", "文字识别", "屏幕取词用，随依赖内置，不需要下载。",
     "TEXT OCR"),
]


def models_root() -> Path:
    base = os.environ.get("TRANSE_MODELS_DIR")
    if base:
        return Path(base)
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(local) / "transE" / "models"


@dataclass
class FileSpec:
    remote: str          # 远端相对路径
    local: str           # 落盘文件名
    size: int = 0        # 字节，仅用于展示与进度
    weight: bool = True  # 是否为模型权重（只有权重才做体积合理性校验）


@dataclass
class ModelSpec:
    id: str
    name: str
    kind: str            # nmt | doc | asr | spk | ocr
    src: str
    tgt: str
    runtime: str         # marian_onnx | llama_server | doc_layout | faster_whisper | onnx_spk | rapidocr | builtin
    quant: str
    speed: int           # 1-5，越大越快
    quality: int         # 1-5，越大越准
    license: str
    files: list[FileSpec] = field(default_factory=list)
    repo: str = ""
    note: str = ""
    builtin: bool = False

    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def size_mb(self) -> float:
        return self.total_size / 1e6

    @property
    def dir(self) -> Path:
        return models_root() / self.kind / self.id

    @property
    def installed(self) -> bool:
        if self.builtin:
            return True
        d = self.dir
        if not d.is_dir():
            return False
        return all((d / f.local).is_file() and (d / f.local).stat().st_size > 0
                   for f in self.files)

    def url(self, spec: FileSpec) -> str:
        return f"{MIRROR}/{self.repo}/resolve/main/{spec.remote}"

    def missing_files(self) -> list[FileSpec]:
        if self.builtin:
            return []
        d = self.dir
        return [f for f in self.files
                if not (d / f.local).is_file() or (d / f.local).stat().st_size == 0]


def _marian(repo: str, quantized: bool, enc_mb: float, dec_mb: float) -> list[FileSpec]:
    tag = "_quantized" if quantized else ""
    return [
        FileSpec(f"onnx/encoder_model{tag}.onnx", "encoder.onnx", int(enc_mb * 1e6)),
        FileSpec(f"onnx/decoder_model_merged{tag}.onnx", "decoder.onnx", int(dec_mb * 1e6)),
        FileSpec("config.json", "config.json", 2000, weight=False),
        FileSpec("generation_config.json", "generation_config.json", 500, weight=False),
        FileSpec("tokenizer_config.json", "tokenizer_config.json", 1000, weight=False),
        FileSpec("special_tokens_map.json", "special_tokens_map.json", 1000, weight=False),
        FileSpec("tokenizer.json", "tokenizer.json", 6_400_000, weight=False),
        FileSpec("vocab.json", "vocab.json", 1_700_000, weight=False),
        FileSpec("source.spm", "source.spm", 800_000, weight=False),
        FileSpec("target.spm", "target.spm", 800_000, weight=False),
    ]


def _whisper(size_mb: float) -> list[FileSpec]:
    """CTranslate2 格式的 Whisper。model.bin 是 fp16 权重，加载时按 int8 量化。

    Systran 的仓库里没有 preprocessor_config.json：base/small/medium 都是
    80 维 mel，faster-whisper 用内置默认值即可，不能把它列进必需文件。
    """
    return [
        FileSpec("model.bin", "model.bin", int(size_mb * 1e6)),
        FileSpec("config.json", "config.json", 2000, weight=False),
        FileSpec("tokenizer.json", "tokenizer.json", 2_200_000, weight=False),
        FileSpec("vocabulary.txt", "vocabulary.txt", 500_000, weight=False),
    ]


def _spk() -> list[FileSpec]:
    """3D-Speaker CAM++ 声纹模型：单文件 ONNX，28 MB，输入 80 维 fbank。"""
    return [FileSpec("3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
                     "campplus.onnx", 28_300_000)]


def _nllb() -> list[FileSpec]:
    return [
        FileSpec("onnx/encoder_model_quantized.onnx", "encoder.onnx", 419_100_000),
        FileSpec("onnx/decoder_model_merged_quantized.onnx", "decoder.onnx", 475_500_000),
        FileSpec("config.json", "config.json", 3000, weight=False),
        FileSpec("generation_config.json", "generation_config.json", 500, weight=False),
        FileSpec("tokenizer_config.json", "tokenizer_config.json", 20000, weight=False),
        FileSpec("special_tokens_map.json", "special_tokens_map.json", 2000, weight=False),
        FileSpec("tokenizer.json", "tokenizer.json", 17_000_000, weight=False),
        FileSpec("sentencepiece.bpe.model", "source.spm", 5_100_000, weight=False),
    ]


CATALOG: list[ModelSpec] = [
    ModelSpec(
        id="dict-zh", name="内置词表（英→中）", kind="nmt", src="en", tgt="zh",
        runtime="builtin", quant="—", speed=5, quality=1, license="本项目",
        builtin=True,
        note="约 300 条界面用语，零依赖、零延迟，超出词表保持原文。",
    ),
    ModelSpec(
        id="opus-mt-en-zh-int8", name="OPUS-MT 英→中 · int8", kind="nmt",
        src="en", tgt="zh", runtime="marian_onnx", quant="int8",
        speed=4, quality=3, license="CC-BY-4.0 (Helsinki-NLP)",
        repo="Xenova/opus-mt-en-zh",
        files=_marian("Xenova/opus-mt-en-zh", True, 52.9, 60.2),
        note="77M 参数的专用双语模型，CPU 单句 20–60ms。推荐默认。",
    ),
    ModelSpec(
        id="opus-mt-en-zh-fp32", name="OPUS-MT 英→中 · fp32", kind="nmt",
        src="en", tgt="zh", runtime="marian_onnx", quant="fp32",
        speed=2, quality=4, license="CC-BY-4.0 (Helsinki-NLP)",
        repo="Xenova/opus-mt-en-zh",
        files=_marian("Xenova/opus-mt-en-zh", False, 209.9, 235.8),
        note="未量化，质量略好，体积和延迟都翻倍。",
    ),
    ModelSpec(
        id="opus-mt-zh-en-int8", name="OPUS-MT 中→英 · int8", kind="nmt",
        src="zh", tgt="en", runtime="marian_onnx", quant="int8",
        speed=4, quality=3, license="CC-BY-4.0 (Helsinki-NLP)",
        repo="Xenova/opus-mt-zh-en",
        files=_marian("Xenova/opus-mt-zh-en", True, 52.9, 60.2),
        note="反向翻译。",
    ),
    ModelSpec(
        id="nllb-200-600m-int8", name="NLLB-200 600M · int8（多语）", kind="nmt",
        src="*", tgt="*", runtime="marian_onnx", quant="int8",
        speed=2, quality=5, license="CC-BY-NC-4.0 (Meta)",
        repo="Xenova/nllb-200-distilled-600M",
        files=_nllb(),
        note="200 语向互译，短语和术语明显强于 OPUS-MT。体积大、单句约 200–400ms。仅非商用。",
    ),
    ModelSpec(
        id="hymt3-1.8b-q4", name="Hy-MT3 1.8B · Q4（混元）", kind="nmt",
        src="*", tgt="*", runtime="llama_server", quant="Q4_K_M",
        speed=2, quality=5, license="Apache-2.0 (腾讯混元)",
        repo="tencent/Hy-MT3-1.8B-GGUF",
        files=[FileSpec("Hy-MT3-1.8B-Q4_K_M.gguf", "Hy-MT3-1.8B-Q4_K_M.gguf",
                        1_348_700_000)],
        note="1.8B 生成式翻译模型，102 语种。界面词和整句都明显强于 OPUS-MT。"
             "有 NVIDIA 显卡自动走 CUDA（一屏约 0.2s），否则 CPU 约 1.1s。",
    ),
    ModelSpec(
        id="doc-layout",
        name="内置版面解析 · PDF / 图片",
        kind="doc", src="*", tgt="*", runtime="doc_layout", quant="—",
        speed=4, quality=3, license="本项目 + Apache-2.0 (RapidOCR)",
        builtin=True,
        note="文字层优先（零识别误差），整页几乎没有文字时才渲染 2× 走 OCR；"
             "按左缘与行距重组成段，表格保留行结构。零下载，随客户端内置，"
             "文件翻译页遇到扫描 PDF 或图片时自动启用。",
    ),
    ModelSpec(
        id="campplus-zh-en",
        name="CAM++ 说话人识别 · 中英",
        kind="spk", src="*", tgt="*", runtime="onnx_spk", quant="fp32",
        speed=5, quality=4, license="Apache-2.0 (3D-Speaker)",
        repo="csukuangfj/speaker-embedding-models",
        files=_spk(),
        note="192 维声纹，28 MB，单句判定约 30 ms。把同一局里的不同队友分开，"
             "锁定对话人后只翻译你关心那个人。不装也能用，只是不区分说话人。",
    ),
    ModelSpec(
        id="ppocr-v3", name="PP-OCRv3 中英识别", kind="ocr", src="*", tgt="*",
        runtime="rapidocr", quant="fp32", speed=4, quality=4, license="Apache-2.0",
        builtin=True,
        note="随 rapidocr-onnxruntime 一起安装，约 13MB，无需单独下载。",
    ),
    ModelSpec(
        id="whisper-base",
        name="Whisper base",
        kind="asr", src="*", tgt="*", runtime="faster_whisper", quant="int8",
        speed=5, quality=2, license="MIT (OpenAI Whisper)",
        repo="Systran/faster-whisper-base",
        files=_whisper(145),
        note="中文识别偏弱，只适合安静环境下的短句。机器较弱时先用它跑通链路。",
    ),
    ModelSpec(
        id="whisper-small",
        name="Whisper small",
        kind="asr", src="*", tgt="*", runtime="faster_whisper", quant="int8",
        speed=4, quality=3, license="MIT (OpenAI Whisper)",
        repo="Systran/faster-whisper-small",
        files=_whisper(484),
        note="推荐。中英识别都可用，CPU 约 0.3–0.6 倍实时：3 秒话约 1–2 秒出字。",
    ),
    ModelSpec(
        id="whisper-medium",
        name="Whisper medium",
        kind="asr", src="*", tgt="*", runtime="faster_whisper", quant="int8",
        speed=2, quality=4, license="MIT (OpenAI Whisper)",
        repo="Systran/faster-whisper-medium",
        files=_whisper(1530),
        note="口音重、背景吵时明显更准，但 CPU 接近实时，建议配独显或只用按键说话。",
    ),
]


def by_id(mid: str) -> ModelSpec | None:
    for m in CATALOG:
        if m.id == mid:
            return m
    return None


def for_pair(src: str, tgt: str) -> list[ModelSpec]:
    return [m for m in CATALOG if m.kind == "nmt"
            and (m.src == src or m.src == "*") and (m.tgt == tgt or m.tgt == "*")]


def installed_nmt() -> list[ModelSpec]:
    return [m for m in CATALOG if m.kind == "nmt" and m.installed]


def asr_specs() -> list[ModelSpec]:
    return [m for m in CATALOG if m.kind == "asr"]


def installed_asr() -> list[ModelSpec]:
    return [m for m in CATALOG if m.kind == "asr" and m.installed]


def spk_specs() -> list[ModelSpec]:
    return [m for m in CATALOG if m.kind == "spk"]


def installed_spk() -> list[ModelSpec]:
    return [m for m in CATALOG if m.kind == "spk" and m.installed]


def catalog_by_kind() -> list[tuple[str, str, str, str, list[ModelSpec]]]:
    """按 CATEGORIES 的顺序返回 (kind, 标题, 说明, 英文小标, 该类模型)。

    注册表里有、CATEGORIES 里没写的类别会被追加在最后，免得新增模型
    因为忘了加分类而整个消失。
    """
    out: list[tuple[str, str, str, str, list[ModelSpec]]] = []
    known = {k for k, *_ in CATEGORIES}
    for kind, title, desc, code in CATEGORIES:
        items = [m for m in CATALOG if m.kind == kind]
        if items:
            out.append((kind, title, desc, code, items))
    for m in CATALOG:
        if m.kind not in known and m.kind not in {k for k, *_ in out}:
            out.append((m.kind, m.kind.upper(), "", m.kind.upper(),
                        [x for x in CATALOG if x.kind == m.kind]))
    return out
