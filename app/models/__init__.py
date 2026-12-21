from .registry import (
    CATALOG, CATEGORIES, NMT_SPECS, ModelSpec, asr_specs, by_id, catalog_by_kind,
    for_pair, installed_asr, installed_nmt, installed_spk, models_root, spk_specs,
)
from .download import Cancelled, Progress, download_model, remove_model, disk_usage
from .nmt_onnx import MarianOnnxTranslator
from .llama_server import LlamaServerTranslator
from .engine_manager import EngineManager


def load_local(spec: ModelSpec, **kw):
    """按 runtime 分派：GGUF 交给 llama-server 子进程，ONNX 走进程内推理。

    **kw 只对 GGUF 有意义（sampling / system_prompt / ctx）；ONNX 那条链没有
    这些概念，硬传等于静默丢配置，所以直接报错而不是吞掉。
    """
    if spec.runtime == "llama_server":
        from .llama_server import load_local as _load_gguf
        return _load_gguf(spec, **kw)
    if kw:
        raise TypeError(
            f"{spec.name} 是 {spec.runtime} 模型，不支持 {', '.join(kw)}")
    from .nmt_onnx import load_local as _load_onnx
    return _load_onnx(spec)


__all__ = [
    "CATALOG", "CATEGORIES", "NMT_SPECS", "ModelSpec", "asr_specs", "by_id",
    "catalog_by_kind", "for_pair", "installed_asr", "installed_nmt",
    "installed_spk", "models_root", "spk_specs",
    "Cancelled", "Progress", "download_model", "remove_model", "disk_usage",
    "MarianOnnxTranslator", "LlamaServerTranslator", "load_local", "EngineManager",
]
