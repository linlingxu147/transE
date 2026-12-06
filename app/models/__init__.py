from .registry import (
    CATALOG, CATEGORIES, ModelSpec, asr_specs, by_id, catalog_by_kind, for_pair,
    installed_asr, installed_nmt, installed_spk, models_root, spk_specs,
)
from .download import Cancelled, Progress, download_model, remove_model, disk_usage
from .nmt_onnx import MarianOnnxTranslator
from .llama_server import LlamaServerTranslator
from .engine_manager import EngineManager


def load_local(spec: ModelSpec):
    """按 runtime 分派：GGUF 交给 llama-server 子进程，ONNX 走进程内推理。"""
    if spec.runtime == "llama_server":
        from .llama_server import load_local as _load_gguf
        return _load_gguf(spec)
    from .nmt_onnx import load_local as _load_onnx
    return _load_onnx(spec)


__all__ = [
    "CATALOG", "CATEGORIES", "ModelSpec", "asr_specs", "by_id", "catalog_by_kind",
    "for_pair", "installed_asr", "installed_nmt", "installed_spk", "models_root",
    "spk_specs",
    "Cancelled", "Progress", "download_model", "remove_model", "disk_usage",
    "MarianOnnxTranslator", "LlamaServerTranslator", "load_local", "EngineManager",
]
