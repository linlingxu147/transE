"""OCR 封装：RapidOCR（PP-OCRv3 ONNX，中英混排）。

这一层做了三件踩过坑的事，缺一个都会让实时链路跑不起来：

1. **limit_type 从 min 改 max**。默认配置会把小图强行放大到最小边 736，
   一张 240px 高的截图被放大到 2764×736，单次 1.3 秒。

2. **固定 onnxruntime 线程数**。默认按物理核数开线程，24 核机器上
   小张量推理被线程调度拖垮：同一张图 800ms，固定 4 线程后 240ms。

3. **输入尺寸归一到固定画布**。onnxruntime 每遇到新的输入形状就要重做
   内存规划，代价约 700ms。ROI 尺寸天然是变化的，不归一化就等于每次
   新尺寸都卡一下。这里按宽度 960 等比缩放，再贴到 128/320/640 三种
   高度画布上，形状集合收敛到 3 个，初始化时全部预热。
"""
from __future__ import annotations

import threading
import time

import cv2
import numpy as np

from .vision import Rect, TextBlock

CANVAS_W = 960
BUCKETS = (128, 320, 640)
MAX_UPSCALE = 3.0


def _configure_ort_threads(intra: int = 4) -> None:
    try:
        import onnxruntime as ort
        import rapidocr_onnxruntime.utils as ru

        base = ort.SessionOptions

        def _factory():
            opts = base()
            opts.intra_op_num_threads = intra
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            return opts

        ru.SessionOptions = _factory
    except Exception:
        pass


class OcrEngine:
    def __init__(self, min_score: float = 0.45):
        _configure_ort_threads(4)
        from rapidocr_onnxruntime import RapidOCR

        self._engine = RapidOCR(
            det_model_path="",
            det_limit_side_len=1280,
            det_limit_type="max",
            use_angle_cls=False,
            rec_model_path="",
            rec_batch_num=1,   # 批量大小固定为 1，避免批维变化触发重新规划
        )
        self.min_score = min_score
        self.last_ms = 0.0
        self.calls = 0

        # 预热三种画布，把首次推理的图优化/内存分配成本挪到启动阶段。
        # 每张都画上字：空白图只走到 det，rec 的形状要真的裁出文字才会初始化，
        # 否则第一次真截图仍要多等 0.6 秒左右。
        try:
            for bh in BUCKETS:
                canvas = np.full((bh, CANVAS_W, 3), 245, dtype=np.uint8)
                scale = max(0.45, bh / 220.0)
                cv2.putText(canvas, "Settings and Exit",
                            (14, int(bh * 0.55)), cv2.FONT_HERSHEY_SIMPLEX,
                            scale, (35, 35, 35), 2, cv2.LINE_AA)
                self._engine(canvas)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def _to_canvas(self, img: np.ndarray) -> tuple[np.ndarray, float]:
        h, w = img.shape[:2]
        scale = CANVAS_W / max(1, w)
        scale = min(scale, MAX_UPSCALE)
        height_needed = h * scale

        bucket = BUCKETS[-1]
        for bh in BUCKETS:
            if height_needed <= bh:
                bucket = bh
                break
        else:
            scale = min(scale, bucket / max(1, h))

        nw = max(1, min(CANVAS_W, int(round(w * scale))))
        nh = max(1, min(bucket, int(round(h * scale))))
        interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
        resized = cv2.resize(img, (nw, nh), interpolation=interp)

        # 用边界中位色填充，避免黑边被当成文字区域
        border = np.concatenate([
            img[0, :, :].reshape(-1, 3), img[-1, :, :].reshape(-1, 3),
            img[:, 0, :].reshape(-1, 3), img[:, -1, :].reshape(-1, 3),
        ])
        fill = np.median(border, axis=0).astype(np.uint8)
        canvas = np.full((bucket, CANVAS_W, 3), fill, dtype=np.uint8)
        canvas[:nh, :nw] = resized
        return canvas, scale

    # ------------------------------------------------------------------
    def _detect(self, img_bgr: np.ndarray, offset: tuple[int, int]) -> list[TextBlock]:
        """单次检测+识别，返回绝对坐标的块。"""
        canvas, scale = self._to_canvas(img_bgr)
        result, _ = self._engine(canvas)

        blocks: list[TextBlock] = []
        for item in (result or []):
            box, text, score = item[0], item[1], float(item[2])
            if not text or score < self.min_score:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            x0 = min(xs) / scale + offset[0]
            x1 = max(xs) / scale + offset[0]
            y0 = min(ys) / scale + offset[1]
            y1 = max(ys) / scale + offset[1]
            rect: Rect = (int(round(x0)), int(round(y0)),
                          max(1, int(round(x1 - x0))), max(1, int(round(y1 - y0))))
            blocks.append(TextBlock(rect=rect, text=text.strip(), score=score))
        return blocks

    def _resplit_crossing(self, img_bgr: np.ndarray, blocks: list[TextBlock],
                          offset: tuple[int, int]) -> list[TextBlock]:
        """把横跨列分隔带的块按带切开、重新识别。

        OCR 的 det 偶尔会把同一行的左右单元格连成一个框，文字混成
        `Weather, date and tReeal-time data`。这种块在下游没法拆——只有一个
        rect、一段文字，group_lines 拿它无从下手，译文只能横跨整行、把列分隔
        线和邻列一起盖掉。只有回到原图、按列分隔带切开再识别一次才能分开。

        只在检测到跨带块时才多跑一次 OCR，正常表格和普通文本不受影响。
        """
        from .vision import detect_column_bands

        bands = detect_column_bands(blocks)
        if not bands:
            return blocks

        out: list[TextBlock] = []
        for b in blocks:
            x, y, w, h = b.rect
            cross = [bd for bd in bands if x < bd[0] and x + w > bd[1]]
            if not cross:
                out.append(b)
                continue
            a, bb = cross[0]
            parts: list[TextBlock] = []
            for sx, sw in ((x, a - x), (bb, x + w - bb)):
                if sw < 12:                       # 太窄，切出来也认不出字
                    continue
                cx, cy = sx - offset[0], y - offset[1]
                if cx < 0 or cy < 0 or cy + h > img_bgr.shape[0] \
                        or cx + sw > img_bgr.shape[1]:
                    continue
                crop = np.ascontiguousarray(img_bgr[cy:cy + h, cx:cx + sw])
                if crop.size == 0:
                    continue
                parts.extend(self._detect(crop, (sx, y)))
            # 切开的两半都没认出来就保留原块，宁可跨列也别把内容弄丢
            out.extend(parts if parts else [b])
        return out

    # ------------------------------------------------------------------
    def run(self, img_bgr: np.ndarray, offset: tuple[int, int] = (0, 0)) -> list[TextBlock]:
        t0 = time.perf_counter()
        if img_bgr is None or img_bgr.size == 0:
            return []

        blocks = self._detect(img_bgr, offset)
        blocks = self._resplit_crossing(img_bgr, blocks, offset)

        self.last_ms = (time.perf_counter() - t0) * 1000
        self.calls += 1
        return blocks


_shared: OcrEngine | None = None
_shared_lock = threading.Lock()


def shared_engine() -> OcrEngine:
    """截图翻译等一次性用途共用的懒加载实例（实时链路仍用自己的实例）。

    启动预热线程和第一次框选可能同时进来，加锁保证只构造一次：
    RapidOCR 建会话约 1 秒，重复构造等于白等。
    """
    global _shared
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                _shared = OcrEngine()
    return _shared


def warm() -> None:
    try:
        shared_engine()
    except Exception:
        pass
