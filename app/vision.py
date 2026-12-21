"""视觉层：分块差分、行/段落重组、文本过滤、背景取样。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import cv2
import numpy as np

Rect = tuple[int, int, int, int]  # x, y, w, h

GRID_W, GRID_H = 16, 9
THUMB_W, THUMB_H = 128, 72
TILE_PX = THUMB_W // GRID_W  # 8

_POPCOUNT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
_ALNUM = re.compile(r"[A-Za-z0-9]")


def _union(a: Rect, b: Rect) -> Rect:
    x0 = min(a[0], b[0])
    y0 = min(a[1], b[1])
    x1 = max(a[0] + a[2], b[0] + b[2])
    y1 = max(a[1] + a[3], b[1] + b[3])
    return (x0, y0, x1 - x0, y1 - y0)


def _overlaps(a: Rect, b: Rect) -> bool:
    return not (a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0]
                or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1])


class TileDiffer:
    """16×9 分块签名差分。

    整帧只做一次 INTER_AREA 缩放，144 个 8×8 小块直接从缩略图上切，
    比逐块裁剪缩放快两个数量级。
    """

    def __init__(self, ham_th: int = 5, mean_th: int = 4, max_rois: int = 4,
                 confirm_frames: int = 1):
        self.ham_th = ham_th
        self.mean_th = mean_th
        self.max_rois = max_rois
        # confirm_frames>=2 时启用「持续变化确认」：
        # 基线只在确认过的块上推进，粒子和闪光只在单帧偏离基线，会被滤掉；
        # 文字换了会持续偏离，第二帧确认后才提交。
        self.confirm_frames = max(1, int(confirm_frames))
        self._sig: np.ndarray | None = None
        self._means: np.ndarray | None = None
        self._prev_changed: np.ndarray | None = None
        self.last_cost_ms = 0.0

    def reset(self) -> None:
        self._sig = None
        self._means = None
        self._prev_changed = None

    def compute(self, frame_bgra: np.ndarray) -> list[Rect]:
        import time
        t0 = time.perf_counter()
        h, w = frame_bgra.shape[:2]
        gray = cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2GRAY)
        small = cv2.resize(gray, (THUMB_W, THUMB_H), interpolation=cv2.INTER_AREA)

        tiles = small.reshape(GRID_H, TILE_PX, GRID_W, TILE_PX).transpose(0, 2, 1, 3)
        means = tiles.mean(axis=(2, 3))
        bits = (tiles >= means[:, :, None, None]).reshape(GRID_H, GRID_W, 64)
        packed = np.ascontiguousarray(np.packbits(bits, axis=-1))
        sig = packed.view(np.uint64).reshape(GRID_H, GRID_W)

        if self._sig is None:
            self._sig = sig
            self._means = means
            self.last_cost_ms = (time.perf_counter() - t0) * 1000
            return [(0, 0, w, h)]  # 首帧全量

        diff = (sig ^ self._sig).view(np.uint8).reshape(GRID_H, GRID_W, 8)
        ham = _POPCOUNT[diff].sum(axis=-1)
        changed = (ham >= self.ham_th) | (np.abs(means - self._means) >= self.mean_th)

        if self.confirm_frames >= 2:
            prev = self._prev_changed
            self._prev_changed = changed
            confirmed = changed if prev is None else (changed & prev)
            # 基线只在确认过的块上推进，未确认的块继续跟老基线比
            self._sig[confirmed] = sig[confirmed]
            self._means[confirmed] = means[confirmed]
            changed = confirmed
        else:
            self._sig = sig
            self._means = means

        if not changed.any():
            self.last_cost_ms = (time.perf_counter() - t0) * 1000
            return []

        mask = np.zeros((GRID_H, GRID_W), dtype=np.uint8)
        mask[changed] = 255
        # 先横后纵：横向断开会把行切碎（识别质量断崖），纵向断开只是多一次调用
        mask = cv2.dilate(mask, np.ones((1, 3), np.uint8))
        mask = cv2.dilate(mask, np.ones((3, 1), np.uint8))

        n, _labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        tile_w, tile_h = w / GRID_W, h / GRID_H
        rects: list[Rect] = []
        for i in range(1, n):
            tx, ty, tw, th, area = stats[i]
            if area <= 0:
                continue
            x0 = max(0, int(tx * tile_w) - 8)
            y0 = max(0, int(ty * tile_h) - 8)
            x1 = min(w, int((tx + tw) * tile_w) + 8)
            y1 = min(h, int((ty + th) * tile_h) + 8)
            if x1 - x0 >= 24 and y1 - y0 >= 12:
                rects.append((x0, y0, x1 - x0, y1 - y0))

        rects = _merge_rects(rects, gap=16)
        if len(rects) > self.max_rois:
            rects = [(0, 0, w, h)]

        self.last_cost_ms = (time.perf_counter() - t0) * 1000
        return rects


class MotionTracker:
    """整帧全局位移检测（滚动/镜头平移），相位相关，亚像素精度。

    在 128×72 灰度缩略图上做 phaseCorrelate，成本 <0.2ms。
    网页滚动时内容整体平移，相关峰尖锐、response 高；局部变化
    （视频播放、粒子、hover）不会产生一致的全局峰，response 低被滤掉。
    返回物理像素位移 (dx, dy)；无可靠全局运动时返回 None。
    """

    def __init__(self, min_response: float = 0.15, min_px: float = 3.0):
        self.min_response = min_response
        self.min_px = min_px
        self._prev: np.ndarray | None = None
        self._win = cv2.createHanningWindow((THUMB_W, THUMB_H), cv2.CV_32F)

    def reset(self) -> None:
        self._prev = None

    def update(self, frame_bgra: np.ndarray) -> tuple[int, int] | None:
        h, w = frame_bgra.shape[:2]
        gray = cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2GRAY)
        small = cv2.resize(gray, (THUMB_W, THUMB_H),
                           interpolation=cv2.INTER_AREA).astype(np.float32)
        prev = self._prev
        self._prev = small
        if prev is None:
            return None
        (dx, dy), resp = cv2.phaseCorrelate(prev, small, self._win)
        if resp < self.min_response:
            return None
        dxp, dyp = dx * (w / THUMB_W), dy * (h / THUMB_H)
        if abs(dxp) < self.min_px and abs(dyp) < self.min_px:
            return None
        # 超过半屏的"位移"是切场景/切窗口，不是滚动，不做补偿
        if abs(dxp) > w * 0.45 or abs(dyp) > h * 0.45:
            return None
        return (int(round(dxp)), int(round(dyp)))


def _merge_rects(rects: list[Rect], gap: int = 16) -> list[Rect]:
    merged = True
    while merged:
        merged = False
        out: list[Rect] = []
        for r in rects:
            expanded = (r[0] - gap, r[1] - gap, r[2] + gap * 2, r[3] + gap * 2)
            for i, o in enumerate(out):
                if _overlaps(expanded, o):
                    out[i] = _union(o, r)
                    merged = True
                    break
            else:
                out.append(r)
        rects = out
    return rects


@dataclass
class TextBlock:
    rect: Rect
    text: str
    score: float = 1.0
    source: str = "ocr"
    meta: dict = field(default_factory=dict)


def detect_column_bands(blocks: list[TextBlock], min_rows: int = 2,
                        min_band: int = 6) -> list[tuple[int, int]]:
    """找出表格的列分隔带（竖直空白区间），返回 [(左边界, 右边界), ...]。

    做法是「按行统计行内间隙，再跨行找共同间隙」，而不是整帧 x 投影。
    区别很关键：OCR 偶尔会把同一行的左右单元格连成一个框（文字混成
    `Weather, date and tReeal-time data`），这种块会把投影上的空白带整个
    填掉，导致该位置检测不出分隔。按行统计则不受影响——连框那一行只是
    不贡献间隙，其余各行照常贡献。

    只靠 gap 阈值区分不了「列间距」和「行内词间距」：表格列间距实测可小到
    20px，而 OCR 把一行拆成两块时的词间距也就几像素，两者量级重叠。
    必须在整帧上找结构，而不是逐块比较。
    """
    if len(blocks) < 2 * min_rows:
        return []
    items = sorted(blocks, key=lambda b: (b.rect[1] + b.rect[3] / 2, b.rect[0]))
    rows: list[list[TextBlock]] = []
    for b in items:
        for row in rows:
            ref = row[0]
            oy0 = max(ref.rect[1], b.rect[1])
            oy1 = min(ref.rect[1] + ref.rect[3], b.rect[1] + b.rect[3])
            if oy1 - oy0 > 0.5 * min(ref.rect[3], b.rect[3]):
                row.append(b)
                break
        else:
            rows.append([b])

    gaps: list[tuple[int, int, int]] = []      # (行号, 间隙左, 间隙右)
    for idx, row in enumerate(rows):
        row.sort(key=lambda b: b.rect[0])
        for i in range(len(row) - 1):
            a = row[i].rect[0] + row[i].rect[2]
            b = row[i + 1].rect[0]
            if b - a >= min_band:               # 太窄的是字间距
                gaps.append((idx, a, b))
    if not gaps:
        return []

    clusters: list[list] = []                  # [左, 右, {行号}]
    for idx, a, b in sorted(gaps, key=lambda g: g[1]):
        for c in clusters:
            if a < c[1] and b > c[0]:           # 与已有簇重叠
                c[0] = min(c[0], a)
                c[1] = max(c[1], b)
                c[2].add(idx)
                break
        else:
            clusters.append([a, b, {idx}])
    return [(c[0], c[1]) for c in clusters if len(c[2]) >= min_rows]


def detect_column_breaks(blocks: list[TextBlock], min_rows: int = 2,
                         tol: int = 8, min_band: int = 6) -> list[int]:
    """列分隔的 x 位置（列带中心）。tol 保留只为兼容旧调用方。"""
    return [(a + b) // 2
            for a, b in detect_column_bands(blocks, min_rows, min_band)]


def _spans_break(rect: Rect, bands: list[tuple[int, int]]) -> bool:
    """块本身是否盖住了一整条列分隔带（说明它是通栏正文，不属于某个单元格）。"""
    if not bands:
        return False
    x0, x1 = rect[0], rect[0] + rect[2]
    return any(x0 <= a and x1 >= b for a, b in bands)


def _crosses_break(a: Rect, b: Rect, bands: list[tuple[int, int]]) -> bool:
    """相邻两块之间的空隙是否压在某条列分隔带上。

    判据必须用带的完整区间，不能用带中心：列带是「所有行左列最右边界」到
    「右列最左边界」的并集，某一行左列文字特别长时会伸进带里（实测左块右
    边界 217 落在带 [111, 248] 内），此时用中心点 179 判断会漏判成"没跨列"，
    两个单元格又被并回一块。
    """
    if not bands:
        return False
    a_right = a[0] + a[2]
    b_left = b[0]
    return any(a_right < bb and b_left > aa for aa, bb in bands)


def group_lines(blocks: list[TextBlock]) -> list[TextBlock]:
    """把散落的识别框合成行。不做这一步，一句话会被拆成几段分别翻译。"""
    if not blocks:
        return []
    bands = detect_column_bands(blocks)
    items = sorted(blocks, key=lambda b: (b.rect[1] + b.rect[3] / 2, b.rect[0]))
    lines: list[list[TextBlock]] = []
    for b in items:
        placed = False
        for line in lines:
            ref = line[0]
            oy0 = max(ref.rect[1], b.rect[1])
            oy1 = min(ref.rect[1] + ref.rect[3], b.rect[1] + b.rect[3])
            overlap = oy1 - oy0
            if overlap > 0.5 * min(ref.rect[3], b.rect[3]):
                line.append(b)
                placed = True
                break
        if not placed:
            lines.append([b])

    out: list[TextBlock] = []
    for line in lines:
        line.sort(key=lambda b: b.rect[0])
        h = int(np.median([b.rect[3] for b in line]))

        # 同一行内间隔过大的块不要合并：典型是同一行左右两个按钮，
        # 背景色完全不同，合成一个框会让底衬盖住另一侧的按钮。
        # 表格同理：左右单元格一旦并成一块，译文就会横跨整行、把列分隔
        # 和邻列一起盖掉。gap 阈值分不开这两种情况（表格列间距可小到 20px），
        # 所以再叠一条结构判据——中间隔着列分隔就一定切开。
        chunks: list[list[TextBlock]] = [[line[0]]]
        for b in line[1:]:
            prev = chunks[-1][-1]
            gap = b.rect[0] - (prev.rect[0] + prev.rect[2])
            if gap > max(2.0 * h, 48) or _crosses_break(prev.rect, b.rect, bands):
                chunks.append([b])
            else:
                chunks[-1].append(b)

        for chunk in chunks:
            parts: list[str] = []
            prev_right = None
            for b in chunk:
                if prev_right is not None and b.rect[0] - prev_right > 0.25 * h:
                    parts.append(" ")
                parts.append(b.text)
                prev_right = b.rect[0] + b.rect[2]
            rect = chunk[0].rect
            for b in chunk[1:]:
                rect = _union(rect, b.rect)
            out.append(TextBlock(
                rect=rect,
                text="".join(parts).strip(),
                score=float(np.mean([b.score for b in chunk])),
                source=chunk[0].source,
                meta={"line_h": h},
            ))
    return out


# 行尾是这些标点，句子已经说完，下一行不该再并进来
_SENT_END = frozenset(".!?。！？…")
# 行尾是这些标点，句子还没完（并列、列举、断词连字符）
_CONT_END = frozenset(",，、;；:：-–—/&")
# 行首是这些标点，多半是接上一行的余文
_CONT_START = frozenset(",.;:!?，。；：、)）]」』”’")
_TRAILING_CLOSE = "\"'”’」』）)]"
# 句尾虚词：下一行即使以大写开头（专有名词）也多半是同一句的续行
_DANGLING = frozenset("""
the a an of to in on at for with from by and or but nor so yet that which who whom
whose is are was were be been being am has have had having do does did will would
shall should can could may might must not no as than into onto over under about
between through during without within against among per via its their his her our
your my this these those there here if when while where what how
""".split())
# 列表项/编号项的开头：新条目一律不并进上一段
_LIST_START = re.compile(
    r"^\s*(?:[•·▪◦●○*\-–—]\s+|\d{1,3}[.)、]\s*|[（(]\d{1,3}[）)]\s*)")


def _continues_sentence(prev: str, nxt: str) -> bool:
    """nxt 是不是 prev 所在句子的换行续写。

    只看标点、大小写、句尾虚词这类便宜信号，宁缺毋滥：把独立条目
    （菜单项、按钮、列表项）误并成一段，底衬会跨行盖掉旁边的控件。
    """
    p = (prev or "").strip()
    n = (nxt or "").strip()
    if not p or not n or _LIST_START.match(n):
        return False
    # 去掉句尾成对的右括号/引号，再看有没有句末标点：如 "…(asr)" 仍是未完句
    core = p.rstrip(_TRAILING_CLOSE + " ")
    if not core:
        return False
    last = core[-1]
    if last in _SENT_END:
        return False
    first = n[0]
    # 英文正文换行：下一行小写开头（或行首是闭合标点）几乎必是续行
    if first.islower() or first in _CONT_START:
        return True
    # 上一行以逗号/冒号/分号/连字符断尾：下一行不管大小写都接着它
    if last in _CONT_END:
        return True
    # 上一行停在虚词上、下一行以大写专有名词开头：如 "...developed by" / "Google ..."
    # 虚词必须是全小写原形（"Save As" 的 As 不算，它只是菜单标签）
    words = re.findall(r"[A-Za-z][A-Za-z'’\-]*", core)
    if words and words[-1] in _DANGLING and first.isalnum():
        return True
    # 中文没有大小写：行尾无句末标点且前一行够长（不是按钮短标签）才算续行
    if _CJK.match(last) and _CJK.match(first) and len(re.sub(r"\s", "", p)) >= 10:
        return True
    return False


def merge_paragraphs(lines: list[TextBlock], max_gap_ratio: float = 0.55,
                     column_bands: list[tuple[int, int]] | None = None,
                     continuation_gap_ratio: float = 1.05) -> list[TextBlock]:
    """把左缘对齐、行高一致、间距小的连续行合成段落，改善长文翻译质量。

    表格里同列的相邻行天然满足"左缘对齐、行高一致、间距小"，会被整列并成
    一个段落——译文于是横跨多行，把这一列的每个单元格都盖掉。检测到列分隔
    时，只要两块都落在同一个单元格宽度内（不横跨列分隔），就不合并。
    通栏正文（横跨列分隔）不受影响，照常合并。

    间距判据分两档：0.55 倍行高以内无条件合并（紧凑段落/列表）；网页正文
    行高常在 1.6–1.8，OCR 字框间的空白会超过 0.55 倍行高，这时只有文字
    上明显是同一句的续行（见 _continues_sentence）才放宽到
    continuation_gap_ratio 倍行高合并。换行被拆开的整段才能一起进翻译，
    按钮、菜单、表格条目仍各自独立。
    """
    if len(lines) < 2:
        return lines
    if column_bands is None:
        column_bands = detect_column_bands(lines)
    items = sorted(lines, key=lambda b: b.rect[1])
    groups: list[list[TextBlock]] = [[items[0]]]
    for b in items[1:]:
        last = groups[-1][-1]
        lx, ly, lw, lh = last.rect
        bx, by, bw, bh = b.rect
        max_h = max(lh, bh)
        same_height = abs(lh - bh) <= 0.35 * max_h
        aligned = abs(lx - bx) <= max(6, 0.12 * max(lw, bw))
        gap = by - (ly + lh)
        # 下界允许轻微重叠：行框高有 1~4px 抖动（hover 下划线/抗锯齿），
        # 若下界贴 0，抖动会让"单行/合并段落"反复翻转，导致整段重翻闪烁。
        close = -0.2 * max_h <= gap <= max_gap_ratio * max_h
        # 行距更大的网页正文：只在文字确认是同一句续行时放宽上限
        follows = (max_gap_ratio * max_h < gap <= continuation_gap_ratio * max_h
                   and _continues_sentence(last.text, b.text))
        # 同一列带内的相邻行是表格的两个单元格，不是同一段落的后续行。
        in_cell = (bool(column_bands)
                   and not _spans_break(last.rect, column_bands)
                   and not _spans_break(b.rect, column_bands))
        if same_height and aligned and not in_cell and (close or follows):
            groups[-1].append(b)
        else:
            groups.append([b])

    out: list[TextBlock] = []
    for g in groups:
        rect = g[0].rect
        for b in g[1:]:
            rect = _union(rect, b.rect)
        line_hs = [b.meta.get("line_h", b.rect[3]) for b in g]
        out.append(TextBlock(
            rect=rect,
            text=" ".join(b.text.strip() for b in g).strip(),
            score=float(np.mean([b.score for b in g])),
            source=g[0].source,
            meta={"line_h": float(np.median(line_hs)), "lines": len(g)},
        ))
    return out


def should_translate(text: str, target_lang: str = "zh") -> bool:
    t = text.strip()
    if len(t) < 2:
        return False
    if not _ALNUM.search(t) and not _CJK.search(t):
        return False
    if re.fullmatch(r"[\d\s\W_]+", t):
        return False

    cjk = len(_CJK.findall(t))
    visible = len(re.sub(r"\s", "", t)) or 1
    if target_lang.startswith("zh"):
        # 用判语器而非裸 CJK 占比：日语汉字句（設定を確認…）占比也可能过半，
        # 裸占比会把日语误判成"已经是中文"而整段不译。
        from .langdetect import detect
        if detect(t) == "zh":
            return False
    else:
        if cjk == 0 and len(_ALNUM.findall(t)) / visible > 0.85:
            return False

    # 短的全大写词（HP / LV / EXP）通常是状态缩写，不译
    if len(t) <= 4 and t.isupper() and not _CJK.search(t):
        return False
    return True


def normalize_key(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


_CODE_KV_LINE = re.compile(r'^\s*["\']?[A-Za-z_][A-Za-z0-9_]*["\']?\s*[:=]\s*\S+')
_CODE_BRACE_LINE = re.compile(r'^\s*[{\[\]}\],;]+\s*$')
_KV_ANY = re.compile(r'["\']?[A-Za-z_][A-Za-z0-9_]*["\']?\s*[:=]\s*\S')
_SNAKE = re.compile(r'[A-Za-z]+_[A-Za-z0-9_]+')


def looks_like_code(text: str) -> bool:
    """识别代码/配置块（JSON、键值参数、snake_case 标识符密集）。

    代码不该被翻译，更不该被覆盖层替换：暗底彩色等宽小字 OCR 误读率高，
    一旦覆盖就把正确代码换成乱码（0.7→e.7、4096→4896）。识别为代码的区域
    直接跳过，保留原文显示。自然语言段落（含个别 system_prompt 之类词）
    不受影响。
    """
    t = text.strip()
    if not t:
        return False
    kv = len(_KV_ANY.findall(t))
    snakes = len(_SNAKE.findall(t))
    braces = t.count("{") + t.count("}")
    lines = [line for line in t.splitlines() if line.strip()]
    structured = sum(1 for line in lines
                     if _CODE_KV_LINE.match(line) or _CODE_BRACE_LINE.match(line))
    if len(lines) >= 2 and structured >= max(2, int(0.6 * len(lines))):
        return True
    if len(lines) == 1:
        # 单行键值 / 单行花括号也是代码（代码块可能被逐行切块）
        if _CODE_BRACE_LINE.match(t):
            return True
        if _CODE_KV_LINE.match(t):
            quoted = ('"' in t) or ("'" in t)
            numeric_val = re.search(r'[:=]\s*[-+]?\d', t) is not None
            if quoted or snakes >= 1 or numeric_val:
                return True
    if kv >= 3 and (snakes >= 2 or braces >= 1):
        return True
    if braces >= 2 and kv >= 2:
        return True
    return False


def sample_bg_color(frame_bgra: np.ndarray, rect: Rect, pad: int = 4) -> tuple[int, int, int]:
    """取矩形外扩一圈像素的中位色作为底衬（中位数，不被文字像素带偏）。"""
    x, y, w, h = rect
    H, W = frame_bgra.shape[:2]
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(W, x + w + pad), min(H, y + h + pad)
    if x1 <= x0 or y1 <= y0:
        return (32, 32, 32)
    roi = frame_bgra[y0:y1, x0:x1, :3]
    if roi.size == 0:
        return (32, 32, 32)
    med = np.median(roi.reshape(-1, 3), axis=0)
    return (int(med[0]), int(med[1]), int(med[2]))


def edge_patch(frame_bgra: np.ndarray, rect: Rect, pad: int = 4) -> np.ndarray | None:
    """L1.5：取左右边界像素做横向线性插值，平面面板几乎看不出补丁。

    只在该区域背景"横向均匀"时可用：左右边界颜色差过大（比如一行文字
    横跨两个不同颜色的按钮），插值会拉出一条横向渐变，比纯色底还难看，
    这种情况直接返回 None，交给上层退化成实底。
    """
    x, y, w, h = rect
    H, W = frame_bgra.shape[:2]
    if w <= 0 or h <= 0:
        return None
    # 退化细条（滚动中截到的半行碎片）不做插值：边界列只要压到一行字，
    # 就会被横向拉成一条贯穿的横纹。
    if h < 6:
        return None
    x0 = max(0, x - pad)
    x1 = min(W - 1, x + w + pad)
    y0 = max(0, y)
    y1 = min(H, y + h)
    if x1 <= x0 or y1 <= y0:
        return None

    left = frame_bgra[y0:y1, x0, :3].astype(np.float32)
    right = frame_bgra[y0:y1, x1, :3].astype(np.float32)

    # 左右边界颜色差异过大 → 背景不横向均匀，不能用插值
    left_med = np.median(left, axis=0)
    right_med = np.median(right, axis=0)
    if float(np.abs(left_med - right_med).max()) > 36.0:
        return None

    # 边界还必须落在"背景"上。子块 bbox 的左右邻列可能正是相邻文字的像素，
    # 此时左右都是字色、彼此相近，会通过上面的均匀性检查，但插值会把字色
    # 横向拉成一条残影横纹。用外扩框之外再往外一圈的像素取中位色当背景基准，
    # 任一边界压字即退回实底。
    # 不能拿框内像素（哪怕是整框或紧贴字形的上下边）算基准：粗体大标题的
    # 字形能占掉框内一半以上像素，中位色会被拉成灰，这里就会误判边界压字、
    # 退回半透明底衬，原文透出来变成残影。
    ring_parts = []
    for ys, xs in (
        (slice(max(0, y0 - 2), y0), slice(x0, x1 + 1)),        # 上
        (slice(y1, min(H, y1 + 2)), slice(x0, x1 + 1)),        # 下
        (slice(y0, y1), slice(max(0, x0 - 2), x0)),            # 左
        (slice(y0, y1), slice(x1 + 1, min(W, x1 + 3))),        # 右
    ):
        part = frame_bgra[ys, xs, :3]
        if part.size:
            ring_parts.append(part.reshape(-1, 3))
    if not ring_parts:
        return None
    ring = np.concatenate(ring_parts, axis=0).astype(np.float32)
    bg = np.median(ring, axis=0)
    if (float(np.abs(left_med - bg).max()) > 28.0
            or float(np.abs(right_med - bg).max()) > 28.0):
        return None

    # 稀疏文字像素会骗过中位数：边界列只要不到一半高度压字，中位数仍是背景色，
    # 但插值会把那几行文字横向拉成贯穿整行的横纹。改用逐行偏差的 95 分位，
    # 存在成段文字行即拒绝插值，退回实底。
    if (float(np.percentile(np.abs(left - bg).max(axis=1), 95)) > 24.0
            or float(np.percentile(np.abs(right - bg).max(axis=1), 95)) > 24.0):
        return None

    # 上下边界也要检查，避免跨越色带
    top = frame_bgra[max(0, y - pad), x0:x1, :3].astype(np.float32)
    bottom = frame_bgra[min(H - 1, y + h + pad - 1), x0:x1, :3].astype(np.float32)
    if float(np.abs(np.median(top, axis=0) - np.median(bottom, axis=0)).max()) > 48.0:
        return None

    t = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :, None]
    patch = left[:, None, :] * (1 - t) + right[:, None, :] * t
    return patch.astype(np.uint8)


def text_color(frame_bgra: np.ndarray, rect: Rect) -> tuple[int, int, int]:
    """估计原文字颜色。

    先定一个"背景主色"，再取偏离主色最远的 10% 像素（文字笔画）的中位色当
    文字色。比"取最暗像素"稳：橙底白字的按钮上，最暗的是橙色底，会取错。
    背景主色有两个候选：外扩框整体中位色（对高亮行里的正文更准）和外扩框
    之外一圈的中位色（对占满框内大半面积的粗体大标题更准），取与框内像素
    整体更接近的那个——谁更像"大面积底色"就用谁。
    """
    x, y, w, h = rect
    H, W = frame_bgra.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(W, x + w), min(H, y + h)
    if x1 <= x0 or y1 <= y0:
        return (235, 235, 235)
    roi = frame_bgra[y0:y1, x0:x1, :3].reshape(-1, 3).astype(np.float32)
    if len(roi) < 8:
        return (235, 235, 235)

    bg = np.array(sample_bg_color(frame_bgra, rect), dtype=np.float32)
    # 外扩框之外再往外一圈（与 edge_patch 的环同口径）
    px0, py0 = max(0, x - 4), max(0, y - 4)
    px1, py1 = min(W, x + w + 4), min(H, y + h + 4)
    ring_parts = []
    for ys, xs in (
        (slice(max(0, py0 - 2), py0), slice(px0, px1)),
        (slice(py1, min(H, py1 + 2)), slice(px0, px1)),
        (slice(py0, py1), slice(max(0, px0 - 2), px0)),
        (slice(py0, py1), slice(px1, min(W, px1 + 2))),
    ):
        part = frame_bgra[ys, xs, :3]
        if part.size:
            ring_parts.append(part.reshape(-1, 3))
    if ring_parts:
        outer = np.median(np.concatenate(ring_parts, axis=0).astype(np.float32), axis=0)
        if (float(np.median(np.linalg.norm(roi - outer, axis=1)))
                < float(np.median(np.linalg.norm(roi - bg, axis=1)))):
            bg = outer

    dist = np.linalg.norm(roi - bg, axis=1)
    thr = np.percentile(dist, 90)
    sel = roi[dist >= thr]
    if len(sel) < 4:
        return (int(bg[0]), int(bg[1]), int(bg[2]))

    fg = np.median(sel, axis=0)
    # 文字色和背景太接近（低对比界面）时退回默认值
    if float(np.linalg.norm(fg - bg)) < 24:
        return (235, 235, 235) if bg.mean() < 128 else (32, 32, 32)
    return (int(fg[0]), int(fg[1]), int(fg[2]))
