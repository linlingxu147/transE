"""ScreenDoc：跨帧存在的区域文档。

核心不变式：
  1. 区域（Region）不是帧的附属品，它跨帧存在；
  2. rev 单调递增，异步结果 rev 不匹配即丢弃；
  3. src 相同的区域共享译文（缓存是数据模型的一部分，不是优化项）。
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field

import numpy as np

from .vision import (
    Rect, TextBlock, normalize_key, sample_bg_color, edge_patch, text_color,
    _union,
)


def iou(a: Rect, b: Rect) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1 = min(a[0] + a[2], b[0] + b[2])
    iy1 = min(a[1] + a[3], b[1] + b[3])
    iw, ih = max(0, ix1 - ix0), max(0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union else 0.0


def _center_in(r: Rect, box: Rect) -> bool:
    cx, cy = r[0] + r[2] / 2, r[1] + r[3] / 2
    return box[0] <= cx <= box[0] + box[2] and box[1] <= cy <= box[1] + box[3]


def _intersects(a: Rect, b: Rect) -> bool:
    return not (a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0]
                or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1])


# OCR 行框高 ≈ 1.6 × 原文字号（det 框含行距与上下伸部），反推原文 nominal 字号。
LINE_H_FACTOR = 1.6


def src_px_of(blk) -> float:
    """从行高反推原文字号；段落用合并前的单行行高，保证段内字号统一。"""
    return float(blk.meta.get("line_h", blk.rect[3])) / LINE_H_FACTOR


def _revive(r: "Region") -> None:
    """重新确认这块还活着：清掉 stale 标记与宽限计数。

    stale 区域在覆盖层里是被隐藏的，stale_n 决定它还能撑几轮。两个标记都只
    增不清的话，被重新匹配上的区域会永久消失（hover 引起的重分组最容易
    触发），或者宽限轮形同虚设。
    """
    r.meta.pop("stale", None)
    r.meta.pop("stale_n", None)


@dataclass
class Region:
    rid: int
    rect: Rect
    src: str
    tgt: str = ""
    score: float = 1.0
    rev: int = 0
    stage: str = "new"            # new | translating | ready
    bg: tuple = (32, 32, 32)      # BGR
    fg: tuple = (235, 235, 235)   # BGR
    patch: np.ndarray | None = None
    src_px: float = 0.0           # 反推的原文字号，供覆盖层继承
    style_rev: int = 0            # 底衬/字色/贴片重采样代数，供覆盖层判重绘
    meta: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return normalize_key(self.src)


class RegionStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._regions: dict[int, Region] = {}
        self._next_id = 1
        self.ocr_calls = 0

    def snapshot(self) -> list[Region]:
        """返回列表快照：每项是浅拷贝（meta 也复制），不暴露活对象。

        OCR 线程在改 rect/src/tgt/meta，调用方若拿活对象逐字段读，会读到
        "新 rect + 旧 tgt"这种撕裂组合；拷贝一次成本很低（几十项）。
        """
        with self._lock:
            out = []
            for r in self._regions.values():
                snap = copy.copy(r)
                snap.meta = dict(r.meta)
                out.append(snap)
            return out

    def get(self, rid: int) -> Region | None:
        with self._lock:
            return self._regions.get(rid)

    def clear(self) -> None:
        with self._lock:
            self._regions.clear()

    def shift_all(self, dx: int, dy: int, bounds: tuple[int, int]) -> bool:
        """全局运动补偿：把所有区域随内容一起平移，返回是否有变化。

        滚动时文字整体移动，区域内容没变，只是位置变了——平移即可让译文
        跟着内容走，不必等下一次 OCR。中心移出画面的区域直接撤下。
        不 bump rev：在途翻译结果仍对应同一内容，落点随区域一起移动。
        """
        if dx == 0 and dy == 0:
            return False
        W, H = bounds
        changed = False
        with self._lock:
            for rid, r in list(self._regions.items()):
                x, y, w, h = r.rect
                nx, ny = x + dx, y + dy
                cx, cy = nx + w / 2, ny + h / 2
                if not (0 <= cx < W and 0 <= cy < H):
                    self._regions.pop(rid, None)
                    changed = True
                elif r.rect != (nx, ny, w, h):
                    r.rect = (nx, ny, w, h)
                    changed = True
        return changed

    def __len__(self) -> int:
        with self._lock:
            return len(self._regions)

    def replace_rect(self, rect: Rect, blocks: list[TextBlock],
                     frame: np.ndarray | None = None,
                     full_frame: bool = False) -> list[Region]:
        """用新的识别结果替换某个脏矩形内的区域，返回需要翻译的区域。

        full_frame=True 表示本次是对整帧的重读（首帧/滚动停稳）：此时
        没被任何新块匹配的旧区域就是"已不在画面里"，立即撤下，不再走
        宽限轮——宽限轮依赖后续脏帧推进，画面停稳后没有后续脏帧，
        幽灵译文会永久残留。
        """
        with self._lock:
            old = [r for r in self._regions.values() if _center_in(r.rect, rect)]
            consumed: set[int] = set()
            pending: list[Region] = []

            # ROI 级闸门：把区域内全部文字按阅读序拼成一个内容串比较。
            # hover 下划线/变色会微调行高，使 merge_paragraphs 在"单行/合并段落"
            # 之间翻转（区域粒度变），逐区域集合比较会误判为内容变化；拼接比较
            # 对重分组免疫。内容没变且几何基本没动 => 纯样式变化，直接跳过。
            # 位置真变了（滚动/移动）IoU 会掉下去，仍正常提交。
            if old and blocks:
                old_seq = sorted(old, key=lambda r: (r.rect[1], r.rect[0]))
                new_seq = sorted(blocks, key=lambda b: (b.rect[1], b.rect[0]))
                old_content = normalize_key(" ".join(r.src for r in old_seq))
                new_content = normalize_key(" ".join(b.text for b in new_seq))
                if old_content == new_content:
                    ou = old[0].rect
                    for r in old[1:]:
                        ou = _union(ou, r.rect)
                    nu = blocks[0].rect
                    for b in blocks[1:]:
                        nu = _union(nu, b.rect)
                    if iou(ou, nu) >= 0.85 and not full_frame:
                        for r in old:
                            _revive(r)
                        return []
                    # full_frame（首帧/停稳重读）是几何权威：即使内容没变也
                    # 继续走逐块匹配，把区域吸附到 OCR 真值，消掉运动补偿
                    # 累积的取整误差。

            deltas: list[tuple[int, int]] = []
            for blk in blocks:
                match = None
                for r in old:
                    if r.rid in consumed:
                        continue
                    if iou(r.rect, blk.rect) >= 0.45:
                        match = r
                        break

                if match is not None:
                    consumed.add(match.rid)
                    _revive(match)
                    deltas.append((blk.rect[0] - match.rect[0],
                                   blk.rect[1] - match.rect[1]))
                    match.src_px = src_px_of(blk)
                    if normalize_key(match.src) != normalize_key(blk.text):
                        match.src = blk.text
                        match.rect = blk.rect
                        match.score = blk.score
                        match.rev += 1
                        # 内容变了就撤下旧译文。旧译文对应的是已经不在画面上的
                        # 文字，而 rect 已经换成新块的——继续画就是拿旧文字盖新
                        # 内容（表格滚动后旧单元格译文压在新段落上）。宁可让原文
                        # 短暂露出来，也不要显示一句错的。
                        match.tgt = ""
                        match.stage = "translating"
                        pending.append(match)
                    else:
                        match.rect = blk.rect  # 位置微调，译文保留
                        match.score = blk.score
                else:
                    # IoU 没配上但文字内容相同：典型是 hover 下划线/变色微调了行框，
                    # 导致段落重新分组、几何匹配失败。此时承袭旧译文与 rev，
                    # 不撤区域、不重翻，避免鼠标一过整段译文闪烁刷新。
                    carry = None
                    key = normalize_key(blk.text)
                    for r in old:
                        if r.rid in consumed:
                            continue
                        if normalize_key(r.src) == key and _intersects(r.rect, blk.rect):
                            carry = r
                            break
                    if carry is not None:
                        consumed.add(carry.rid)
                        _revive(carry)
                        deltas.append((blk.rect[0] - carry.rect[0],
                                       blk.rect[1] - carry.rect[1]))
                        carry.rect = blk.rect
                        carry.score = blk.score
                        carry.src_px = src_px_of(blk)
                        continue
                    region = Region(rid=self._next_id, rect=blk.rect,
                                    src=blk.text, score=blk.score, rev=1,
                                    src_px=src_px_of(blk))
                    self._next_id += 1
                    self._regions[region.rid] = region
                    consumed.add(region.rid)
                    pending.append(region)

            # 残差再锚定：全帧重读时，用已匹配区域的吸附偏移把未匹配的 stale
            # 旧区域一起平移，消掉"旧译文等新译文"窗口里的滚动 lag（露字顶/压字）。
            if full_frame and deltas:
                mdx = int(np.median([d[0] for d in deltas]))
                mdy = int(np.median([d[1] for d in deltas]))
                if mdx or mdy:
                    for r in old:
                        if r.rid not in consumed:
                            x, y, w, h = r.rect
                            r.rect = (x + mdx, y + mdy, w, h)

            # 未被匹配的旧区域：不立即撤下（撤下会露出原文造成闪烁）。
            # 有新块覆盖的标记 stale 继续显示旧译文，等新区域就绪原子替换；
            # 没有新块覆盖的（文字真被移除）宽限一轮后撤下。
            #
            # 两个坑：
            # 1. 全帧重读是几何权威。没匹配上就是"已不在画面里"，即使与新块
            #    相交也立即撤下——相交却不匹配，说明这块的内容或位置已经变了，
            #    继续画旧译文只会压在新内容上（表格滚动时最明显：旧单元格译文
            #    盖在新段落上）。
            # 2. 局部脏区里 stale 区域必须每次都计数。旧实现只在"不与任何新块
            #    相交"时才递增 stale_n，一旦相交就永远停在 stale，store 里会
            #    永久留着幽灵区域。
            for r in old:
                if r.rid in consumed:
                    continue
                if full_frame:
                    self._regions.pop(r.rid, None)
                    continue
                n = r.meta.get("stale_n", 0) + 1
                r.meta["stale_n"] = n
                if n >= 2:
                    self._regions.pop(r.rid, None)
                else:
                    r.meta["stale"] = True

            # 采样底衬 / 文字色 / L1.5 边缘插值贴片
            if frame is not None:
                for region in self._regions.values():
                    if _intersects(region.rect, rect):
                        region.bg = sample_bg_color(frame, region.rect)
                        region.fg = text_color(frame, region.rect)
                        region.patch = edge_patch(frame, region.rect)
                        # 文字没变、只换底色/高亮时 rev 不动；递增 style_rev
                        # 让覆盖层知道底衬变了要重绘，否则旧贴片会一直残留。
                        region.style_rev += 1

            return pending

    def apply_translation(self, rid: int, rev: int, text: str) -> Region | None:
        with self._lock:
            r = self._regions.get(rid)
            if r is None or r.rev != rev:
                return None  # 过期结果，直接丢弃
            r.tgt = text
            r.stage = "ready"
            _revive(r)
            # 新译文就绪：原子替换，移除被它覆盖的 stale 旧区域，
            # 保证同一帧内"旧译文->新译文"，不出现空窗。
            for rid_old, ro in list(self._regions.items()):
                if rid_old != rid and ro.meta.get("stale") and _intersects(ro.rect, r.rect):
                    self._regions.pop(rid_old, None)
            return r
