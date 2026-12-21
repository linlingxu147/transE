"""文件翻译后端：Word / TXT / Markdown、PDF 与图片。

和实时链路共用 ``TranslateService``：同一份缓存、术语层与本地引擎。
文档按段落（长段再切句）翻译；PDF 与图片先走 ``docparse`` 还原版面，
有文字层就读文字层，没有就渲染后 OCR，再把译文原位写回。
"""
from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from .docparse import IMAGE_EXTS

DOC_EXTS = {".docx", ".txt", ".md"}
PDF_EXTS = {".pdf"}
SUPPORTED_EXTS = DOC_EXTS | PDF_EXTS | IMAGE_EXTS

_SENTENCE_EDGES = (". ", "? ", "! ", "。", "！", "？", "；", "; ", "\n")

_CJK_TEXT = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


class Cancelled(Exception):
    """用户点停止。"""


@contextmanager
def _atomic_output(out: Path):
    """先写同目录临时文件、成功后再 os.replace。

    文件翻译在后台线程跑，用户关窗或进程被杀时如果直接写目标路径，留下的
    是半截 docx/pdf/png（还可能被当成"已完成"）。临时文件保留原扩展名，
    PyMuPDF 按扩展名判断保存格式，`.part` 不能顶掉 `.pdf/.png`。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f"{out.stem}.part{out.suffix}")
    try:
        yield tmp
        os.replace(tmp, out)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def kind_of(path: str | Path) -> str:
    ext = Path(path).suffix.lower()
    if ext in DOC_EXTS:
        return "doc"
    if ext in PDF_EXTS:
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    return ""


def output_path(src: str | Path, out_dir: str | Path, lang: str,
                used: set[str] | None = None) -> Path:
    p = Path(src)
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    stem, ext = p.stem, p.suffix.lower()
    if ext in IMAGE_EXTS:
        ext = ".png"       # 回写后的图片统一存 PNG：JPEG 二次压缩会把文字糊掉
    name = f"{stem}_{lang}{ext}"
    if used is not None:
        # 不同目录下的同名文件不互相覆盖
        n = 2
        while name in used:
            name = f"{stem}_{n}_{lang}{ext}"
            n += 1
        used.add(name)
    return d / name


def split_text(text: str, limit: int = 180) -> list[str]:
    """长段按句号/分号切块，切点留在下一块开头，拼回去还是原文。"""
    if len(text) <= limit:
        return [text]
    out: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            window = text[start:end]
            cut = max(window.rfind(edge) for edge in _SENTENCE_EDGES)
            # 太靠前的切点会让块长忽长忽短，不如硬切
            if cut >= limit // 2:
                end = start + cut + len(next(
                    e for e in _SENTENCE_EDGES if window.rfind(e) == cut))
        out.append(text[start:end])
        start = end
    return out


def wait_engine(service, manager, timeout: float = 20.0) -> None:
    """主引擎还在后台加载时等它，别让文档掉进逐词词典兜底。"""
    if getattr(service, "primary", None) is not None or manager is None:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        eng = getattr(manager, "engine", None)
        if eng is not None:
            service.primary = eng
            return
        if not getattr(manager, "busy", False):
            return
        time.sleep(0.05)


def translate_lines(service, texts: list[str], target: str,
                    on_progress=None, cancelled=None, batch: int = 48) -> list[str]:
    """分批翻译，返回与输入严格等长的结果。"""
    out: list[str] = [""] * len(texts)
    for start in range(0, len(texts), batch):
        if cancelled is not None and cancelled():
            raise Cancelled()
        chunk = texts[start:start + batch]
        res = service.translate(chunk, target)
        if len(res) != len(chunk):
            raise ValueError(f"翻译结果数量不符：{len(res)} != {len(chunk)}")
        out[start:start + len(chunk)] = [str(v) for v in res]
        if on_progress is not None:
            on_progress(start + len(chunk), len(texts))
    return out


def _report(on_progress, done: int, total: int) -> None:
    if on_progress is not None:
        on_progress(done, total)


# ------------------------------------------------------------------ 文档
def _table_paragraphs(table):
    for row in table.rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                yield p
            for nested in cell.tables:
                yield from _table_paragraphs(nested)


def _docx_paragraphs(doc):
    """正文 + 表格（含嵌套）+ 页眉页脚，按文档顺序。"""
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, doc)
        elif child.tag == qn("w:tbl"):
            yield from _table_paragraphs(Table(child, doc))
    for section in doc.sections:
        for part in (section.header, section.footer,
                     section.first_page_header, section.first_page_footer,
                     section.even_page_header, section.even_page_footer):
            try:
                for p in part.paragraphs:
                    yield p
                for table in part.tables:
                    yield from _table_paragraphs(table)
            except Exception:
                pass    # 有些文档没有独立首页/偶数页页眉页脚


def _paragraph_runs(paragraph):
    from docx.text.run import Run
    try:
        parts = list(paragraph.iter_inner_content())
    except AttributeError:
        return list(paragraph.runs)
    runs: list = []
    for part in parts:
        if isinstance(part, Run):
            runs.append(part)
        else:
            runs.extend(getattr(part, "runs", []))
    return runs


def _translate_docx(src: Path, out: Path, service, target: str,
                    on_progress=None, cancelled=None) -> dict:
    from docx import Document

    doc = Document(str(src))
    records: list[tuple[list, int]] = []   # (runs, 该段切了几块)
    texts: list[str] = []
    for paragraph in _docx_paragraphs(doc):
        runs = _paragraph_runs(paragraph)
        text = "".join(r.text for r in runs)
        if not text.strip():
            continue
        chunks = split_text(text)
        records.append((runs, len(chunks)))
        texts.extend(chunks)

    done = translate_lines(service, texts, target,
                           on_progress=on_progress, cancelled=cancelled)
    pos = 0
    for runs, n in records:
        translated = "".join(done[pos:pos + n])
        pos += n
        if runs:
            runs[0].text = translated
            for r in runs[1:]:
                r.text = ""
    with _atomic_output(out) as tmp:
        doc.save(str(tmp))
    return {"segments": len(texts), "paragraphs": len(records)}


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _translate_plain(src: Path, out: Path, service, target: str,
                     on_progress=None, cancelled=None) -> dict:
    raw = src.read_bytes()
    lines = _decode_text(raw).splitlines(keepends=True)
    idxs = [i for i, line in enumerate(lines) if line.strip()]
    texts = [split_text(lines[i].rstrip("\r\n")) for i in idxs]
    flat = [chunk for chunks in texts for chunk in chunks]
    done = translate_lines(service, flat, target,
                           on_progress=on_progress, cancelled=cancelled)
    pos = 0
    for i, chunks in zip(idxs, texts):
        n = len(chunks)
        body = "".join(done[pos:pos + n])
        pos += n
        nl = "\r\n" if lines[i].endswith("\r\n") else "\n" if lines[i].endswith("\n") else ""
        lines[i] = body + nl
    # newline=""：按原文行尾原样写回，别让 Windows 的换行翻译把 \r\n 变成 \r\r\n
    with _atomic_output(out) as tmp:
        with tmp.open("w", encoding="utf-8", newline="") as f:
            f.write("".join(lines))
    return {"segments": len(flat), "paragraphs": len(idxs)}


def translate_doc(src: str | Path, out: str | Path, service, target: str,
                  on_progress=None, cancelled=None) -> dict:
    src, out = Path(src), Path(out)
    if src.suffix.lower() == ".docx":
        return _translate_docx(src, out, service, target, on_progress, cancelled)
    return _translate_plain(src, out, service, target, on_progress, cancelled)


# ------------------------------------------------------------- PDF / 图片
def _font_for(text: str, target: str) -> str:
    """CJK 走内置中文字体；纯拉丁文本用 helv，否则每个字母都被撑成全角。"""
    if target.lower().startswith(("zh", "cn")) and _CJK_TEXT.search(text):
        return "china-s"
    return "helv"


def _cover_rect(unit):
    """遮盖范围：段落按字号外扩，单元格向内收一点，别压掉表格框线。"""
    import pymupdf

    from .docparse import DocCell

    x0, y0, x1, y1 = unit.bbox
    if isinstance(unit, DocCell):
        pad = 1.2
    else:
        pad = max(1.0, unit.size * 0.12)
    return pymupdf.Rect(x0 - pad, y0 - pad, x1 + pad, y1 + pad)


def _text_rect(page, para):
    """写译文的范围：上下给余量，横向给松量，避免中文刚写完就折行。"""
    import pymupdf

    x0, y0, x1, y1 = para.bbox
    rect = pymupdf.Rect(x0, y0 - para.size * 0.18, x1, y1 + para.size * 0.22)
    rect.x1 = min(page.rect.x1 - 6,
                  rect.x0 + max(rect.width * 1.5, rect.width + 36))
    return rect


def _cell_rect(cell):
    """单元格内边距：留出框线与文字之间的呼吸，宁可缩字不压线。"""
    import pymupdf

    x0, y0, x1, y1 = cell.bbox
    px = min(4.0, (x1 - x0) * 0.08)
    py = min(3.0, (y1 - y0) * 0.12)
    return pymupdf.Rect(x0 + px, y0 + py, x1 - px, y1 - py)


def _px_rect(para, scale: float) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = para.bbox
    return (max(0, int(x0 * scale) - 2), max(0, int(y0 * scale) - 2),
            max(2, int((x1 - x0) * scale) + 4),
            max(2, int((y1 - y0) * scale) + 4))


def _bg_rgb(img, para, scale: float) -> tuple[float, float, float]:
    from .vision import sample_bg_color

    b, g, r = sample_bg_color(img, _px_rect(para, scale), pad=2)
    return (r / 255.0, g / 255.0, b / 255.0)


def _fg_rgb(img, para, scale: float) -> tuple[float, float, float]:
    from .vision import text_color

    b, g, r = text_color(img, _px_rect(para, scale))
    return (r / 255.0, g / 255.0, b / 255.0)


def _write_text(page, rect, text: str, size: float, color, target: str) -> None:
    font = _font_for(text, target)
    fs = max(6.0, min(40.0, size))
    for _ in range(6):
        spare = page.insert_textbox(rect, text, fontname=font, fontsize=fs,
                                    color=color, lineheight=1.12)
        # 负值表示塞不下；按 0.82 逐档缩字号，最多六档
        if spare >= -0.5:
            return
        fs *= 0.82
    page.insert_text((rect.x0, rect.y1 - 2), text[:80], fontname=font,
                     fontsize=max(5.0, fs), color=color)


def _translatable(paras, target: str):
    from .vision import should_translate

    return [p for p in paras if p.text.strip() and should_translate(p.text, target)]


def _changed_pairs(paras, done):
    return [(p, str(t).strip()) for p, t in zip(paras, done)
            if str(t).strip() and str(t).strip() != p.text.strip()]


def _table_cells(parsed) -> list:
    return [cell for page in parsed.pages for table in page.tables
            for cell in table.cells]


def _with_originals(group, tables) -> list[tuple[object, str]]:
    """扫描件整块铺底后，未翻译的单元格（数字、符号）要把原文写回去。"""
    covered = {id(unit) for unit, _ in group}
    extra = [(cell, cell.text) for table in tables for cell in table.cells
             if cell.text.strip() and id(cell) not in covered]
    return group + extra


def _table_bg(img, table, scale: float) -> tuple[float, float, float]:
    """整张表的底色：取表格外圈中位色，用来先铺平再重画网格。"""
    from .vision import sample_bg_color

    x0, y0, x1, y1 = table.bbox
    rect = (int(x0 * scale), int(y0 * scale),
            max(2, int((x1 - x0) * scale)), max(2, int((y1 - y0) * scale)))
    b, g, r = sample_bg_color(img, rect, pad=6)
    return (r / 255.0, g / 255.0, b / 255.0)


def _fill_table(page, img, table, scale: float) -> None:
    """扫描件表格先铺整块底色：原图线条与文字一起抹平，再统一重画。"""
    import pymupdf

    color = _table_bg(img, table, scale)
    page.draw_rect(pymupdf.Rect(*table.bbox), color=color, fill=color, width=0)


def _draw_table_grid(page, table) -> None:
    """只给扫描件补画网格；文字层表格的矢量框线在遮盖时被保留，不重复画。"""
    if table.source != "ocr":
        return
    color = table.line_color
    x0, y0, x1, y1 = table.bbox
    for x in table.x_edges:
        page.draw_line((x, y0), (x, y1), color=color, width=1.5)
    for y in table.y_edges:
        page.draw_line((x0, y), (x1, y), color=color, width=1.5)


def _write_units(page, group, img, scale: float, target: str) -> None:
    """把一批段落/单元格写回一页：先铺全部底衬，再多遍写文字。"""
    import pymupdf

    from .docparse import DocCell

    for unit, _text in group:
        cover = _cover_rect(unit)
        if img is not None:
            fill_ = _bg_rgb(img, unit, scale)
            page.draw_rect(cover, color=fill_, fill=fill_, width=0)
        elif isinstance(unit, DocCell):
            # 单元格不能填白：白矩形会把压在格线上的边框一起盖掉。
            # 无填充 redact 只删文字对象，线条原样保留。
            page.add_redact_annot(cover)
        else:
            lum = (0.299 * unit.color[0] + 0.587 * unit.color[1]
                   + 0.114 * unit.color[2])
            # 浅色字配深底，红字框用白底会把字洗掉
            page.add_redact_annot(
                cover, fill=(0, 0, 0) if lum > 0.65 else (1, 1, 1))

    if img is None:
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )

    for unit, text in group:
        color = _fg_rgb(img, unit, scale) if img is not None else unit.color
        if isinstance(unit, DocCell):
            rect = _cell_rect(unit)
            size = min(unit.size, max(6.0, (unit.bbox[3] - unit.bbox[1]) * 0.7))
        else:
            rect = _text_rect(page, unit)
            size = unit.size
        _write_text(page, rect, text, size, color, target)


def translate_pdf(src: str | Path, out: str | Path, service, target: str,
                  on_progress=None, cancelled=None) -> dict:
    import pymupdf

    from .docparse import SCAN_SCALE, paragraphs, parse_pdf, render_page

    src, out = Path(src), Path(out)
    parsed = parse_pdf(src)
    if parsed.line_count == 0 and not _table_cells(parsed):
        raise ValueError("PDF 里没有可翻译的文字（扫描页也未识别出内容）")

    units = _translatable(paragraphs(parsed) + _table_cells(parsed), target)
    if not units:
        raise ValueError("没有需要翻译的内容：文字可能已是目标语言")

    done = translate_lines(service, [u.text for u in units], target,
                           on_progress=on_progress, cancelled=cancelled)
    pairs = _changed_pairs(units, done)
    if not pairs:
        raise ValueError("翻译结果为空，未写入文件")

    by_page: dict[int, list[tuple[object, str]]] = {}
    for unit, text in pairs:
        by_page.setdefault(unit.page, []).append((unit, text))

    doc = pymupdf.open(str(src))
    try:
        for pi, group in by_page.items():
            page = doc[pi]
            info = parsed.pages[pi]
            img = render_page(page, SCAN_SCALE) if info.kind == "scan" else None
            if img is not None:
                for table in info.tables:
                    _fill_table(page, img, table, SCAN_SCALE)
                group = _with_originals(group, info.tables)
            _write_units(page, group, img, SCAN_SCALE, target)
            for table in info.tables:
                _draw_table_grid(page, table)

        with _atomic_output(out) as tmp:
            doc.save(str(tmp), garbage=3, deflate=True)
    finally:
        doc.close()

    table_count = sum(len(p.tables) for p in parsed.pages)
    return {"segments": len(units), "paragraphs": len(units),
            "tables": table_count, "scanned_pages": parsed.scanned_pages}


def translate_image(src: str | Path, out: str | Path, service, target: str,
                    on_progress=None, cancelled=None) -> dict:
    """图片翻译：OCR → 分段翻译 → 把译文画回原图，输出 PNG。

    写回借 PyMuPDF 的 CJK 字体与排版能力：把图片包成单页 PDF，画完再按
    1:1 渲染回位图。这样不必依赖 GUI 线程，也不用手动找中文字体文件。
    """
    import cv2
    import pymupdf

    from .docparse import paragraphs, parse_image

    src, out = Path(src), Path(out)
    parsed = parse_image(src)
    img = parsed.pages[0].pixmap
    units = _translatable(paragraphs(parsed) + _table_cells(parsed), target)
    if not units:
        raise ValueError("图片里没有可翻译的文字")

    done = translate_lines(service, [u.text for u in units], target,
                           on_progress=on_progress, cancelled=cancelled)
    pairs = _changed_pairs(units, done)
    if not pairs:
        raise ValueError("翻译结果为空，未写入文件")

    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("图片编码失败")
    h, w = img.shape[:2]
    # 先包成单页 PDF：图像文档不能直接绘图，PDF 页面才有 Shape 与文字排版。
    doc = pymupdf.open()
    doc.new_page(width=float(w), height=float(h))
    page = doc[0]
    page.insert_image(page.rect, stream=buf.tobytes())
    try:
        for table in parsed.pages[0].tables:
            _fill_table(page, img, table, 1.0)
        pairs = _with_originals(pairs, parsed.pages[0].tables)
        _write_units(page, pairs, img, 1.0, target)
        for table in parsed.pages[0].tables:
            _draw_table_grid(page, table)

        pix = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        with _atomic_output(out) as tmp:
            pix.save(str(tmp))
    finally:
        doc.close()

    return {"segments": len(units), "paragraphs": len(units),
            "tables": len(parsed.pages[0].tables), "scanned_pages": 1}


def translate_file(src: str | Path, out: str | Path, service, target: str,
                   on_progress=None, cancelled=None) -> dict:
    kind = kind_of(src)
    if kind == "doc":
        return translate_doc(src, out, service, target, on_progress, cancelled)
    if kind == "pdf":
        return translate_pdf(src, out, service, target, on_progress, cancelled)
    if kind == "image":
        return translate_image(src, out, service, target, on_progress, cancelled)
    raise ValueError(f"不支持的文件类型：{Path(src).suffix}")
