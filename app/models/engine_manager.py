"""本地引擎生命周期：后台加载、单实例常驻、失败可回退。

加载 opus-mt 约 3–4 秒、NLLB 约 15 秒，必须放后台线程，否则界面会卡死。
同一时刻只保留一个引擎常驻，切换时先建新的再释放旧的。
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal

from .registry import ModelSpec, by_id, for_pair


class EngineManager(QObject):
    loading = Signal(str)
    loaded = Signal(str, float)      # engine name, load ms
    failed = Signal(str)
    unloaded = Signal()

    def __init__(self):
        super().__init__()
        self._engine = None
        self._spec: ModelSpec | None = None
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._gen = 0                # 代号，丢弃过期的加载结果

    @property
    def engine(self):
        return self._engine

    @property
    def spec(self) -> ModelSpec | None:
        return self._spec

    @property
    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def load_async(self, model_id: str) -> None:
        # 任何一次新的选择都让在途加载作废：包括切到内置词表、未知模型、
        # 未安装模型这些提前返回的分支。否则旧 worker 落盘时会把用户后来
        # 选的引擎悄悄覆盖掉。
        self._gen += 1
        gen = self._gen
        spec = by_id(model_id)
        if spec is None:
            self.failed.emit(f"未知模型：{model_id}")
            return
        if spec.kind != "nmt":
            # 文档理解 / OCR / 声纹不是翻译引擎，误配进配置也不能把它当引擎加载
            self.failed.emit(f"{spec.name} 不是翻译模型，不能作为当前引擎")
            return
        if spec.builtin or spec.runtime == "builtin":
            with self._lock:
                self._engine = None
                self._spec = spec
            self.loaded.emit("dict", 0.0)
            return
        if not spec.installed:
            self.failed.emit(f"{spec.name} 尚未下载")
            return
        if self._spec is not None and self._spec.id == spec.id and self._engine is not None:
            self.loaded.emit(self._engine.name, 0.0)
            return

        self.loading.emit(spec.name)

        def work():
            import time
            t0 = time.perf_counter()
            # GGUF 要常驻 1.5GB，两个实例同时活着会直接把内存吃穿，
            # 所以换模型时先掐掉旧的再起新的（ONNX 不需要，可以并存）。
            # 过期 worker 不能碰已经被新选择装上的引擎。
            if spec.runtime == "llama_server":
                with self._lock:
                    if gen != self._gen:
                        return
                    old = self._engine
                    self._engine = None
                if old is not None and hasattr(old, "close"):
                    try:
                        old.close()
                    except Exception:
                        pass
            try:
                if spec.runtime == "llama_server":
                    from .llama_server import load_local as load_gguf
                    eng = load_gguf(spec)
                else:
                    from .nmt_onnx import load_local
                    eng = load_local(spec)
                ms = (time.perf_counter() - t0) * 1000
            except Exception as exc:
                if gen == self._gen:
                    self.failed.emit(f"{spec.name} 加载失败：{type(exc).__name__}: {exc}")
                return
            if gen != self._gen:
                # 用户已经切到别的模型，这条引擎没人接手：GGUF 是子进程，
                # 不关就成孤儿（常驻 1.5GB 显存/内存）
                if hasattr(eng, "close"):
                    try:
                        eng.close()
                    except Exception:
                        pass
                return
            with self._lock:
                self._engine = eng
                self._spec = spec
            self.loaded.emit(eng.name, ms)

        self._worker = threading.Thread(target=work, daemon=True)
        self._worker.start()

    def unload(self) -> None:
        self._gen += 1
        with self._lock:
            old = self._engine
            self._engine = None
            self._spec = None
        if old is not None and hasattr(old, "close"):
            try:
                old.close()      # llama-server 是子进程，不关会变成孤儿
            except Exception:
                pass
        self.unloaded.emit()

    def shutdown(self) -> None:
        """退出程序时调用，确保子进程跟着走。"""
        self.unload()

    def best_for(self, src: str, tgt: str) -> ModelSpec | None:
        """在已安装模型里挑默认引擎。

        实时覆盖对延迟敏感，先按速度挑，同速再比质量——
        否则会自动选中 NLLB（单句 700ms+），实时链路直接拖垮。
        """
        avail = [m for m in for_pair(src, tgt) if m.installed and not m.builtin]
        if not avail:
            return None
        avail.sort(key=lambda m: (m.speed, m.quality), reverse=True)
        return avail[0]
