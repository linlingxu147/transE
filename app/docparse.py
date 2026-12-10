"""文档理解：把 PDF 与图片还原成带版面坐标的段落。

PDF 先读文字层——零识别误差、带字号与原文字色；整页几乎拿不到文字时才
按 2× 渲染成图走 OCR，所以扫描件、图片型说明书能进同一条翻译链路。

输出只有一种东西：``DocPara``（页码 + bbox + 文字 + 字号 + 颜色）。
翻译层不关心它来自文字层还是 OCR，写回层也不关心——坐标单位统一是
PDF 点（扫描页已换算）或图片像素。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

# 一页少于这么多可见字符就当没有文字层。扫描 PDF 常带页码或水印，
# 按 0 判定会把整页正文漏掉。
SCAN_CHAR_THRESHOLD = 24

# 扫描页渲染倍率：2× 够 OCR 认小字；再高只是白烧内存，坐标换算也更繁琐。
SCAN_SCALE = 2.0

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


@dataclass
class DocLine:
    page: int
    bbox: tuple[float, float, float, float]      # x0, y0, x1, y1
    text: str
    size: float = 11.0
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)   # RGB 0–1
    confidence: float = 1.0
    source: str = "text"                          # text | ocr


@dataclass
class DocPara:
    page: int
    bbox: tuple[float, float, float, float]
    text: str
    size: float = 11.0
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    source: str = "text"


@dataclass
class DocCell:
    row: int
    col: int
    bbox: tuple[float, float, float, float]
    text: str = ""
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    page: int = 0
    size: float = 11.0


@dataclass
class DocTable:
    page: int
    bbox: tuple[float, float, float, float]
    rows: int
    cols: int
    cells: list[DocCell] = field(default_factory=list)
    x_edges: list[float] = field(default_factory=list)
    y_edges: list[float] = field(default_factory=list)
    line_color: tuple[float, float, float] = (0.55, 0.55, 0.55)
    has_ruling: bool = False        # 原始表格有没有可见框线
    source: str = "text"            # text | ocr


@dataclass
class DocPage:
    index: int
    width: float
    height: float
    lines: list[DocLine] = field(default_factory=list)
    tables: list[DocTable] = field(default_factory=list)
    kind: str = "text"                            # text | scan
    pixmap: np.ndarray | None = None              # 图片页的 BGR 原图，写回取色用


@dataclass
class ParsedDoc:
    kind: str                                     # pdf | image
    pages: list[DocPage] = field(default_factory=list)
    scale: float = 1.0                            # 扫描页渲染倍率

    @property
    def line_count(self) -> int:
        return sum(len(p.lines) for p in self.pages)

    @property
    def scanned_pages(self) -> int:
        return sum(1 for p in self.pages if p.kind == "scan")


# ------------------------------------------------------------------ 读图
def imread(path: str | Path) -> np.ndarray | None:
    """cv2.imread 在中文路径上直接返回 None，统一走 imdecode。"""
    import cv2

    try:
        buf = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


# ------------------------------------------------------------------ OCR
def _ocr_lines(img_bgr: np.ndarray, *, page: int = 0,
               scale: float = 1.0) -> list[DocLine]:
    from .ocr import shared_engine
    from .vision import group_lines

    blocks = group_lines(shared_engine().run(img_bgr))
    out: list[DocLine] = []
    for b in blocks:
        text = (b.text or "").strip()
        if not text:
            continue
        x, y, w, h = b.rect
        out.append(DocLine(
            page=page,
            bbox=(x / scale, y / scale, (x + w) / scale, (y + h) / scale),
            text=text,
            size=max(5.0, (h / scale) * 0.82),
            confidence=b.score,
            source="ocr",
        ))
    return out


# ------------------------------------------------------------------ PDF
def _srgb_to_rgb(color: int) -> tuple[float, float, float]:
    try:
        import pymupdf

        r, g, b = pymupdf.sRGB_to_rgb(int(color))
        return (r / 255.0, g / 255.0, b / 255.0)
    except Exception:
        return (0.0, 0.0, 0.0)


def _text_lines(page, pi: int) -> list[DocLine]:
    out: list[DocLine] = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = "".join(s.get("text", "") for s in spans).strip()
            if not text:
                continue
            x0, y0, x1, y1 = line["bbox"]
            size = float(spans[0].get("size", 11.0)) if spans else 11.0
            color = _srgb_to_rgb(spans[0].get("color", 0)) if spans else (0.0, 0.0, 0.0)
            out.append(DocLine(page=pi, bbox=(x0, y0, x1, y1), text=text,
                               size=max(5.0, min(36.0, size)), color=color))
    out.sort(key=lambda ln: (round(ln.bbox[1], 1), ln.bbox[0]))
    return out


def render_page(page, scale: float) -> np.ndarray:
    """把 PDF 页渲染成 BGR 数组。扫描页 OCR 与写回取色共用同一倍率。"""
    import pymupdf

    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n)
    return np.ascontiguousarray(arr[:, :, :3])


# ------------------------------------------------------------------ 表格
def _merge_edges(vals: list[float], tol: float = 2.0) -> list[float]:
    """把相距 2pt 内的重复线位并成一个：双线框、粗线都会给出两条边。"""
    out: list[float] = []
    for v in sorted(vals):
        if out and abs(v - out[-1]) <= tol:
            out[-1] = (out[-1] + v) / 2.0
        else:
            out.append(v)
    return out


def _pdf_rules(page, bbox) -> tuple[list[float], list[float]]:
    """从矢量 drawings 里取单元格边界。

    只认跨度超过表宽/表高一半的线：表头上方的装饰线、页边框不会混进来。
    """
    xs: list[float] = []
    ys: list[float] = []
    bw, bh = bbox.x1 - bbox.x0, bbox.y1 - bbox.y0
    for d in page.get_drawings():
        for it in d.get("items", []):
            if it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.x - p2.x) <= 1.0 and p1.x >= bbox.x0 - 2 and p1.x <= bbox.x1 + 2:
                    lo, hi = min(p1.y, p2.y), max(p1.y, p2.y)
                    if hi - lo >= bh * 0.5:
                        xs.append(p1.x)
                elif abs(p1.y - p2.y) <= 1.0 and p1.y >= bbox.y0 - 2 and p1.y <= bbox.y1 + 2:
                    lo, hi = min(p1.x, p2.x), max(p1.x, p2.x)
                    if hi - lo >= bw * 0.5:
                        ys.append(p1.y)
            elif it[0] == "re":
                r = it[1]
                if (bbox.x0 - 2 <= r.x0 and r.x1 <= bbox.x1 + 2
                        and bbox.y0 - 2 <= r.y0 and r.y1 <= bbox.y1 + 2):
                    xs.extend([r.x0, r.x1])
                    ys.extend([r.y0, r.y1])
    return _merge_edges(xs), _merge_edges(ys)


def _pdf_tables(page, pi: int) -> list[DocTable]:
    import pymupdf

    try:
        found = page.find_tables()
    except Exception:
        return []       # 页面畸形或版本差异，退化成纯段落解析
    tables: list[DocTable] = []
    for tf in found.tables:
        rows, cols = int(tf.row_count), int(tf.col_count)
        if rows < 1 or cols < 1:
            continue
        bbox = tuple(float(v) for v in tf.bbox)
        xs, ys = _pdf_rules(page, pymupdf.Rect(bbox))
        exact = len(xs) == cols + 1 and len(ys) == rows + 1
        text_rows = tf.extract()
        cells: list[DocCell] = []
        for ri, row in enumerate(tf.rows):
            for ci, cb in enumerate(row.cells):
                if cb is None:
                    continue        # 合并单元格的占位
                if exact:
                    rect = (xs[ci], ys[ri], xs[ci + 1], ys[ri + 1])
                else:
                    rect = (float(cb[0]), float(cb[1]), float(cb[2]), float(cb[3]))
                txt = ""
                if ri < len(text_rows) and ci < len(text_rows[ri]):
                    txt = (text_rows[ri][ci] or "").strip()
                h_cell = rect[3] - rect[1]
                cells.append(DocCell(row=ri, col=ci, bbox=rect, text=txt, page=pi,
                                     size=min(14.0, max(6.0, h_cell * 0.35))))
        if not cells:
            continue
        if not exact:
            xs = _merge_edges([c.bbox[0] for c in cells] + [c.bbox[2] for c in cells])
            ys = _merge_edges([c.bbox[1] for c in cells] + [c.bbox[3] for c in cells])
        tables.append(DocTable(page=pi, bbox=bbox, rows=rows, cols=cols, cells=cells,
                               x_edges=xs, y_edges=ys,
                               has_ruling=exact, source="text"))
    return tables


def _pdf_tables_by_rules(page, pi: int, lines: list[DocLine]) -> list[DocTable]:
    """find_tables 的兜底：直接拿矢量线条重建网格。

    find_tables 在「表格下方还有正文」等版面下会整页返回 0，但线条本身
    是可靠的。这里按横线的左右端点分组，同宽的横线归为一张表。
    """
    hsegs: list[tuple[float, float, float]] = []
    vsegs: list[tuple[float, float, float]] = []
    for d in page.get_drawings():
        for it in d.get("items", []):
            if it[0] != "l":
                continue
            p1, p2 = it[1], it[2]
            if abs(p1.x - p2.x) <= 1.0:
                vsegs.append((float(p1.x), min(p1.y, p2.y), max(p1.y, p2.y)))
            elif abs(p1.y - p2.y) <= 1.0:
                hsegs.append((float(p1.y), min(p1.x, p2.x), max(p1.x, p2.x)))
    if len(hsegs) < 2 or len(vsegs) < 2:
        return []

    groups: list[dict] = []
    for y, x0, x1 in sorted(hsegs, key=lambda s: (s[1], s[0])):
        for g in groups:
            if abs(x0 - g["x0"]) <= 6 and abs(x1 - g["x1"]) <= 6:
                g["ys"].append(y)
                g["y0"] = min(g["y0"], y)
                g["y1"] = max(g["y1"], y)
                break
        else:
            groups.append({"ys": [y], "y0": y, "y1": y, "x0": x0, "x1": x1})

    page_area = max(1.0, page.rect.width * page.rect.height)
    tables: list[DocTable] = []
    for g in groups:
        ys = _merge_edges(g["ys"])
        xs = _merge_edges([v[0] for v in vsegs
                           if g["y0"] - 2 <= v[1] and v[2] <= g["y1"] + 2
                           and g["x0"] - 2 <= v[0] <= g["x1"] + 2])
        if len(xs) < 2 or len(ys) < 2:
            continue
        rows, cols = len(ys) - 1, len(xs) - 1
        if rows * cols < 2 or rows + cols < 4:
            continue
        w, h = xs[-1] - xs[0], ys[-1] - ys[0]
        if w * h > page_area * 0.85:
            continue        # 整页边框，不是表格
        cells = [DocCell(row=r, col=c, bbox=(xs[c], ys[r], xs[c + 1], ys[r + 1]),
                         page=pi,
                         size=min(14.0, max(6.0, (ys[r + 1] - ys[r]) * 0.35)))
                 for r in range(rows) for c in range(cols)]
        for ln in lines:
            cx = (ln.bbox[0] + ln.bbox[2]) / 2
            cy = (ln.bbox[1] + ln.bbox[3]) / 2
            for cell in cells:
                x0, y0, x1, y1 = cell.bbox
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    cell.text = _join([cell.text, ln.text])
                    break
        tables.append(DocTable(page=pi, bbox=(xs[0], ys[0], xs[-1], ys[-1]),
                               rows=rows, cols=cols, cells=cells,
                               x_edges=xs, y_edges=ys,
                               has_ruling=True, source="text"))
    return tables


def _peaks(sub: np.ndarray, axis: int, ratio: float, offset: float) -> list[float]:
    """在线条掩码里找成段的投影峰，返回合并后的坐标（像素）。"""
    if axis == 1:
        sums = sub.sum(axis=1) / 255.0
        base = max(1, sub.shape[1])
    else:
        sums = sub.sum(axis=0) / 255.0
        base = max(1, sub.shape[0])
    groups: list[list[int]] = []
    for i, v in enumerate(sums):
        if v < base * ratio:
            continue
        if groups and i - groups[-1][-1] <= 2:
            groups[-1].append(i)
        else:
            groups.append([i])
    return [offset + sum(g) / len(g) for g in groups]


def _ocr_tables(img: np.ndarray, lines: list[DocLine], page: int,
                scale: float) -> tuple[list[DocTable], set[int]]:
    """在扫描页/图片上找带框线的表格，并把 OCR 行按中心点塞进单元格。

    只认「横竖线都成组」的连通块：两栏正文没有框线，不会被误判成表格；
    无框表格这一版不单独重建，仍按段落翻译。
    """
    import cv2

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                               cv2.THRESH_BINARY_INV, 25, 15)
    h, w = bw.shape
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(16, w // 25), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(16, h // 25)))
    hm = cv2.morphologyEx(bw, cv2.MORPH_OPEN, hk)
    vm = cv2.morphologyEx(bw, cv2.MORPH_OPEN, vk)
    mask = cv2.bitwise_or(hm, vm)

    n, _labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    boxes: list[tuple] = []
    for i in range(1, n):
        x, y, bw_, bh_, area = (int(stats[i][0]), int(stats[i][1]),
                                int(stats[i][2]), int(stats[i][3]),
                                int(stats[i][4]))
        if area < 400 or bw_ < 60 or bh_ < 40 or bw_ * bh_ > 0.85 * w * h:
            continue
        sub_h = hm[y:y + bh_, x:x + bw_]
        sub_v = vm[y:y + bh_, x:x + bw_]
        ys = _peaks(sub_h, 1, 0.35, y)
        xs = _peaks(sub_v, 0, 0.35, x)
        if len(xs) < 2 or len(ys) < 2:
            continue
        rows, cols = len(ys) - 1, len(xs) - 1
        if rows * cols < 2 or rows + cols < 4:
            continue
        boxes.append((x, y, bw_, bh_, xs, ys))

    # 内层框（单元格装饰线）可能自成连通块，被外层表框包住时丢掉
    keep = []
    for b in boxes:
        bx0, by0, bx1, by1 = b[0], b[1], b[0] + b[2], b[1] + b[3]
        contained = any(
            o is not b and o[0] <= bx0 and o[1] <= by0
            and o[0] + o[2] >= bx1 and o[1] + o[3] >= by1
            and (o[2] * o[3]) > (b[2] * b[3])
            for o in boxes
        )
        if not contained:
            keep.append(b)

    tables: list[DocTable] = []
    used: set[int] = set()
    for x, y, bw_, bh_, xs, ys in keep:
        xsp = [v / scale for v in xs]
        ysp = [v / scale for v in ys]
        rows, cols = len(ysp) - 1, len(xsp) - 1
        cells: list[DocCell] = []
        for r in range(rows):
            for c in range(cols):
                cells.append(DocCell(row=r, col=c, page=page,
                                     bbox=(xsp[c], ysp[r], xsp[c + 1], ysp[r + 1])))
        assigned: list[list[DocLine]] = [[] for _ in cells]
        for idx, ln in enumerate(lines):
            if idx in used:
                continue
            cx = (ln.bbox[0] + ln.bbox[2]) / 2
            cy = (ln.bbox[1] + ln.bbox[3]) / 2
            for ci, cell in enumerate(cells):
                x0, y0, x1, y1 = cell.bbox
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    cell.text = _join([cell.text, ln.text])
                    if len(assigned[ci]) == 0:
                        cell.size = ln.size
                    assigned[ci].append(ln)
                    used.add(idx)
                    break
        sel = img[y:y + bh_, x:x + bw_][mask[y:y + bh_, x:x + bw_] > 0]
        if len(sel):
            med = np.median(sel.reshape(-1, 3), axis=0)
            color = (float(med[2]) / 255.0, float(med[1]) / 255.0, float(med[0]) / 255.0)
        else:
            color = (0.55, 0.55, 0.55)
        # 同一张表统一字号：逐格继承会让「数量」比「名称」大一号
        sizes = [c.size for c in cells if c.text]
        if sizes:
            row_h = min(ysp[r + 1] - ysp[r] for r in range(rows))
            base = min(float(np.median(sizes)), max(6.0, row_h * 0.32))
            for c in cells:
                c.size = base
        tables.append(DocTable(
            page=page,
            bbox=(x / scale, y / scale, (x + bw_) / scale, (y + bh_) / scale),
            rows=rows, cols=cols, cells=cells, x_edges=xsp, y_edges=ysp,
            line_color=color, has_ruling=True, source="ocr"))
    return tables, used


def _inside(bbox, outer, margin: float = 1.0) -> bool:
    x0, y0, x1, y1 = bbox
    ox0, oy0, ox1, oy1 = outer
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return ox0 - margin <= cx <= ox1 + margin and oy0 - margin <= cy <= oy1 + margin


def parse_pdf(path: str | Path) -> ParsedDoc:
    import pymupdf

    doc = pymupdf.open(str(path))
    if doc.needs_pass:
        doc.close()
        raise ValueError("PDF 有密码，先解除保护再翻译")
    pages: list[DocPage] = []
    try:
        for pi, page in enumerate(doc):
            lines = _text_lines(page, pi)
            if sum(len(ln.text) for ln in lines) < SCAN_CHAR_THRESHOLD:
                img = render_page(page, SCAN_SCALE)
                lines = _ocr_lines(img, page=pi, scale=SCAN_SCALE)
                tables, used = _ocr_tables(img, lines, pi, SCAN_SCALE)
                if used:
                    lines = [ln for i, ln in enumerate(lines) if i not in used]
                kind = "scan"
            else:
                kind = "text"
                # 先按矢量线条重建：find_tables 的 bbox 常是文字紧框，外框线会漏
                tables = _pdf_tables_by_rules(page, pi, lines)
                if not tables:
                    tables = _pdf_tables(page, pi)
                if tables:
                    # 表格单元格的文字已经从表里取过，段落层不能再翻一遍
                    lines = [ln for ln in lines
                             if not any(_inside(ln.bbox, t.bbox) for t in tables)]
            pages.append(DocPage(index=pi, width=float(page.rect.width),
                                 height=float(page.rect.height),
                                 lines=lines, tables=tables, kind=kind))
    finally:
        doc.close()
    return ParsedDoc(kind="pdf", pages=pages, scale=SCAN_SCALE)


def parse_image(path: str | Path) -> ParsedDoc:
    img = imread(path)
    if img is None:
        raise ValueError(f"读不出图片：{Path(path).name}")
    h, w = img.shape[:2]
    lines = _ocr_lines(img, page=0)
    tables, used = _ocr_tables(img, lines, 0, 1.0)
    if used:
        lines = [ln for i, ln in enumerate(lines) if i not in used]
    page = DocPage(index=0, width=float(w), height=float(h), lines=lines,
                   tables=tables, kind="scan", pixmap=img)
    return ParsedDoc(kind="image", pages=[page], scale=1.0)


def parse(path: str | Path) -> ParsedDoc:
    ext = Path(path).suffix.lower()
    if ext == ".pdf":
        return parse_pdf(path)
    if ext in IMAGE_EXTS:
        return parse_image(path)
    raise ValueError(f"不支持的文档类型：{ext}")


# --------------------------------------------------------------- 段落重组
def _join(parts: list[str]) -> str:
    """拼段落：中文之间不塞空格，英文用空格，行尾连字符接回原词。"""
    out = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if not out:
            out = part
        elif out.endswith("-"):
            out = out[:-1] + part
        elif _CJK.search(out[-1]) and _CJK.search(part[0]):
            out += part
        else:
            out += " " + part
    return out


def _group(page: DocPage) -> list[DocPara]:
    """按左缘、行高与行距把行并成段。

    两栏排版左右缘不同，不会被并成一栏；标题字号差得远，也不会被并进正文。
    """
    lines = sorted(page.lines, key=lambda ln: (ln.bbox[1], ln.bbox[0]))
    if not lines:
        return []
    groups: list[list[DocLine]] = [[lines[0]]]
    for ln in lines[1:]:
        last = groups[-1][-1]
        lx0, ly0, lx1, ly1 = last.bbox
        x0, y0, x1, y1 = ln.bbox
        lh, h = ly1 - ly0, y1 - y0
        same_h = abs(lh - h) <= 0.35 * max(lh, h, 1e-6)
        aligned = abs(lx0 - x0) <= max(6.0, 0.12 * max(lx1 - lx0, x1 - x0))
        gap = y0 - ly1
        # 下界给一点负数：行框有 1–4px 抖动，贴 0 会让段落反复拆合。
        close = -0.2 * max(lh, h) <= gap <= 0.6 * max(lh, h)
        if same_h and aligned and close:
            groups[-1].append(ln)
        else:
            groups.append([ln])

    out: list[DocPara] = []
    for g in groups:
        x0 = min(ln.bbox[0] for ln in g)
        y0 = min(ln.bbox[1] for ln in g)
        x1 = max(ln.bbox[2] for ln in g)
        y1 = max(ln.bbox[3] for ln in g)
        sizes = sorted(ln.size for ln in g)
        out.append(DocPara(
            page=page.index,
            bbox=(x0, y0, x1, y1),
            text=_join([ln.text for ln in g]),
            size=sizes[len(sizes) // 2],
            color=g[0].color,
            source=g[0].source,
        ))
    return out


def paragraphs(parsed: ParsedDoc) -> list[DocPara]:
    out: list[DocPara] = []
    for page in parsed.pages:
        out.extend(_group(page))
    return out
