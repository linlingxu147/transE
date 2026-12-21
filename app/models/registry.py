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
    ("llm", "语境理解", "屏幕语境监督与生词解释用的通用小模型，异步运行不挡翻译。",
     "CONTEXT LLM"),
]

# 大型翻译模型的「最低 / 推荐配置」：像游戏配置表那样挂在模型行下方，
# 按模型 id 索引，只有这里列出的才展开——OPUS-MT / NLLB 是纯 CPU、不挑显卡，
# 没有显卡/显存信息可标，就不放表。
# 每行 = (项目, 最低配置, 推荐配置)；数值取自 README 实测表，改实测数字时
# 这里要一起改，免得页面和文档对不上。纯展示数据，不参与下载或引擎加载。
NMT_SPECS: dict[str, list[tuple[str, str, str]]] = {
    "hymt3-1.8b-q4": [
        ("显卡", "不需要，纯 CPU", "NVIDIA，4 GB 显存 + CUDA"),
        ("显存 / 内存", "约 1.5 GB 内存", "约 1.5 GB 显存"),
        ("磁盘", "1.35 GB", "1.35 GB，建议 SSD"),
    ],
    "hymt3-7b-q4": [
        ("显卡", "不需要，纯 CPU", "NVIDIA，8 GB 显存 + CUDA"),
        ("显存 / 内存", "约 6 GB 内存", "约 6.1 GB 显存（全层上卡）"),
        ("磁盘", "5.1 GB", "5.1 GB，建议 SSD"),
    ],
}


def models_root() -> Path:
    base = os.environ.get("TRANSE_MODELS_DIR")
    if base:
        return Path(base)
    # 默认跟着项目走：模型、配置、缓存、日志全在 ROOT 下，拷走整个项目就是
    # 一套完整可运行的东西。TRANSE_MODELS_DIR 仍可覆盖（测试/多机共享）。
    # 以前默认 %LOCALAPPDATA%/transE/models，会把 10GB 权重悄悄写到 C 盘。
    return Path(__file__).resolve().parents[2] / "models"


@dataclass
class FileSpec:
    remote: str          # 远端相对路径
    local: str           # 落盘文件名
    size: int = 0        # 字节，仅用于展示与进度
    weight: bool = True  # 是否为模型权重（只有权重才做体积合理性校验）
    # 可选内容哈希，**只在下载完成那一刻校验**（见 download._fetch）。
    # 目前没有任何一个 spec 声明它——所以线上实际门槛只有 0.9 体积比，
    # "体积对、内容坏"的文件仍然会被当成已安装。要补哈希用
    # `python tools/hash_models.py` 生成当前已安装文件的声明，
    # 确认这些文件本身是好的之后再填进来。
    # 不在 installed()/file_complete() 里算：那儿每次刷界面都会调，权重动辄
    # 2.8 GB，算一遍要几秒，等于把 UI 冻住。
    sha256: str = ""


# 权重文件要接近声明体积才算完整：下载中断留下的半截模型会被引擎当成完整
# 文件加载，然后报一堆看不懂的错。阈值放到 90% 是因为注册表里的体积是按 MB
# 四舍五入的估计值，卡太死会把正常文件误判成半截、每次启动都重下。
WEIGHT_COMPLETE_RATIO = 0.9


def file_complete(path: Path, f: FileSpec) -> bool:
    """**便宜的**完整性判据：只看存在与体积，不读内容。

    刻意不校验 `f.sha256`：这个函数被 installed() 每次刷模型页都调用一遍，
    权重按 GB 算，逐个算哈希会把界面冻住几秒。内容校验只在下载收尾做一次
    （download._fetch），落盘之后信任它——真要复验，用 tools/hash_models.py。
    """
    try:
        actual = path.stat().st_size
    except OSError:
        return False
    if actual <= 0:
        return False
    if f.weight and f.size and actual < f.size * WEIGHT_COMPLETE_RATIO:
        return False
    return True


@dataclass
class ModelSpec:
    id: str
    name: str
    kind: str            # nmt | doc | asr | spk | ocr
    src: str
    tgt: str
    runtime: str         # marian_onnx | llama_server | doc_layout | faster_whisper | sherpa_stream | sherpa_qwen3 | onnx_spk | rapidocr | builtin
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
        return all(file_complete(d / f.local, f) for f in self.files)

    def url(self, spec: FileSpec) -> str:
        return f"{MIRROR}/{self.repo}/resolve/main/{spec.remote}"

    def missing_files(self) -> list[FileSpec]:
        if self.builtin:
            return []
        d = self.dir
        return [f for f in self.files if not file_complete(d / f.local, f)]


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
        id="hymt3-7b-q4", name="Hy-MT3 7B · Q4（混元·离线档）", kind="nmt",
        src="*", tgt="*", runtime="llama_server", quant="Q4_K_M",
        speed=1, quality=5, license="Apache-2.0 (腾讯混元)",
        repo="tencent/Hy-MT3-7B-GGUF",
        files=[FileSpec("Hy-MT3-7B-Q4_K_M.gguf", "Hy-MT3-7B-Q4_K_M.gguf",
                        5_145_531_232)],
        note="质量档。权重 5.1GB，8GB 显存刚好能全层上卡（加 KV 约 6.1GB），"
             "但吞吐只有 25–40 token/s：整屏 8–15 秒。适合文件翻译、游戏汉化、"
             "整篇文档，不要用于实时取词——那条路请留 1.8B。显存不够会自动退回 "
             "CPU，约 3–4 秒/屏。",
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
        id="nemotron-3.5-streaming-0.6b",
        name="Nemotron 3.5 ASR 0.6B · 流式",
        kind="asr", src="*", tgt="*", runtime="sherpa_stream", quant="int8",
        speed=5, quality=4, license="NVIDIA Open Model License",
        repo="csukuangfj2/sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-560ms-int8-2026-06-11",
        files=[
            FileSpec("encoder.int8.onnx", "encoder.int8.onnx", 657_601_403),
            FileSpec("decoder.int8.onnx", "decoder.int8.onnx", 14_978_075),
            FileSpec("joiner.int8.onnx", "joiner.int8.onnx", 9_504_438),
            FileSpec("tokens.txt", "tokens.txt", 131_440, weight=False),
        ],
        note="流式字幕主力。600M 的 cache-aware FastConformer-RNNT，560ms 分块，"
             "int8 约 680MB；CPU 就能实时（把显卡留给 Hy-MT3 翻译）。40 个 locale，"
             "含英/日/俄与中文（中、日属宽覆盖档）；自带标点、大小写与自动语种，"
             "边说边出灰字预览，静音收句后出译文。",
    ),
    ModelSpec(
        id="qwen3-asr-0.6b",
        name="Qwen3-ASR 0.6B · 高精度",
        kind="asr", src="*", tgt="*", runtime="sherpa_qwen3", quant="int8",
        speed=3, quality=5, license="Apache-2.0 (Qwen)",
        repo="csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        files=[
            FileSpec("conv_frontend.onnx", "conv_frontend.onnx", 44_148_281),
            FileSpec("encoder.int8.onnx", "encoder.int8.onnx", 182_491_662),
            FileSpec("decoder.int8.onnx", "decoder.int8.onnx", 755_914_231),
            FileSpec("tokenizer/vocab.json", "tokenizer/vocab.json", 2_776_833,
                     weight=False),
            FileSpec("tokenizer/merges.txt", "tokenizer/merges.txt", 1_671_853,
                     weight=False),
            FileSpec("tokenizer/tokenizer_config.json",
                     "tokenizer/tokenizer_config.json", 12_487, weight=False),
        ],
        note="整句高精度备选。0.6B 的 Qwen3-ASR（sherpa-onnx 离线 ONNX，约 0.99GB，"
             "Apache-2.0）：30 语种 + 22 种中文方言，中/英/日/俄都准。收句后整句识别，"
             "没有灰字预览；固定 CPU，实测 RTF≈0.15–0.26（5 秒句约 1.2 秒出字）。"
             "日语、中文准度要求高时在语音页把识别模型换成它。",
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
    ModelSpec(
        # id 保留 1.5 作为稳定配置键；官方 GGUF 仓库已改名为 1.8，
        # 旧 repo `PaddlePaddle/PaddleOCR-VL-GGUF` 实际不存在（下载 404）。
        id="paddleocr-vl-1.5", name="PaddleOCR-VL 1.8 · 精读", kind="ocr",
        src="*", tgt="*", runtime="vlm", quant="Q4_K_M",
        speed=3, quality=5, license="Apache-2.0 (PaddlePaddle)",
        repo="PaddlePaddle/PaddleOCR-VL-1.8-GGUF",
        files=[FileSpec("PaddleOCR-VL-1.8-GGUF.gguf", "PaddleOCR-VL-1.8-GGUF.gguf",
                        935_768_736),
               FileSpec("PaddleOCR-VL-1.8-GGUF-mmproj.gguf",
                        "PaddleOCR-VL-1.8-GGUF-mmproj.gguf", 881_770_560),
               FileSpec("chat_template.jinja", "chat_template.jinja", 1831,
                        weight=False)],
        note="OCR 专用视觉模型。表格全召回且输出结构化网格，风格化游戏文字比 RapidOCR 少漏，"
             "补 Windows OCR 丢小号粗体、RapidOCR 认不出描边艺术字的洞。"
             "用于框选精读与贴图难例；速率约 1–2 秒/图，不进实时主链路。",
    ),
    ModelSpec(
        id="qwen3-vl-2b", name="Qwen3-VL 2B · 通用视觉", kind="ocr",
        src="*", tgt="*", runtime="vlm", quant="Q4_K_M",
        speed=2, quality=5, license="Apache-2.0 (阿里云)",
        repo="Qwen/Qwen3-VL-2B-Instruct-GGUF",
        files=[FileSpec("Qwen3VL-2B-Instruct-Q4_K_M.gguf",
                        "Qwen3VL-2B-Instruct-Q4_K_M.gguf", 1_107_409_952),
               FileSpec("mmproj-Qwen3VL-2B-Instruct-F16.gguf",
                        "mmproj-Qwen3VL-2B-Instruct-F16.gguf", 819_394_848)],
        note="2B 通用视觉模型。官方 GGUF，共 1.93GB。实测：认字 3/5（PaddleOCR-VL 5/5），"
             "但能按官方 bbox_2d 格式给出 5 处文字框和文字标签。适合与 PaddleOCR-VL "
             "组成「专用模型认字 + 通用模型定位」的组合，替代 RapidOCR 的 fuzzy match。",
    ),
    ModelSpec(
        id="qwen2.5-1.5b-q4", name="Qwen2.5 1.5B · 语境监督", kind="llm",
        src="*", tgt="*", runtime="llama_server", quant="Q4_K_M",
        speed=4, quality=3, license="Apache-2.0 (Qwen)",
        repo="Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        files=[FileSpec("qwen2.5-1.5b-instruct-q4_k_m.gguf",
                        "qwen2.5-1.5b-instruct-q4_k_m.gguf", 1_065_000_000)],
        note="异步监督者：读当前屏幕产出主题/语域/术语表，注入快环修跨域错译、保术语一致。"
             "不挡逐行翻译（快环延迟基本不变）。术语表偏短语级，7B+ 更稳。",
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
