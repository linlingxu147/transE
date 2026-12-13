"""贴图文字适配器：图片里"画死"的游戏文字。

和文本文件不同，这里的文字必须先 OCR 出来，回写时还得把原文从图里擦掉再
把译文画回去——直接盖字会变成两层字叠在一起，比不翻还难看。

能力边界（很重要）：
  - 纯色/平滑背景：局部 inpaint + 重绘，效果可用；
  - 渐变/纹理背景：擦除处会有痕迹，必须人工过一遍；
  - 带描边/阴影的艺术字：OCR 可能漏字，颜色采样也会偏，属于难例。
所以这个适配器产出的是**可回写的补丁图**，不是"无人工干预的最终美术资源"。

视觉模型在这里不是必需品：OCR 由项目内置的 RapidOCR 完成并给出文字框；
PaddleOCR-VL 只在你装了它、且 RapidOCR 认不出风格化字时才需要换上来。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ..guard import is_translatable
from ..units import Unit
from .base import Adapter

_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".bmp", ".webp")
BBOX_PROMPT = (
    "Detect every text region in the image. Output a JSON ARRAY with one object "
    "per text region, covering ALL of them, in this format: "
    '[{"bbox_2d": [x1, y1, x2, y2], "label": "<the exact text>"}]. '
    "Coordinates are integers normalized to 0-1000, in reading order. "
    "Output the JSON array only, no prose."
)
# 文字像素与局部底色的灰度差阈值。必须压低：抗锯齿边缘只比底色深一点点，
# 阈值高了会把这些浅色像素留在图上，回写后就是一圈虚线残影。
_DIFF = 12


def _gray(bgr) -> Any:
    import cv2
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)


def _text_color(bgr) -> tuple[int, int, int]:
    """取文字颜色：按亮度取最亮的一批像素。

    游戏 UI 文字基本是"亮字 + 深描边"或"深字 + 亮底"。用边框底色反推会被
    描边污染（实测把 はじめる 测成灰绿、設定 测成青绿），而亮度法稳定：
    亮字取前 10%，暗字取后 10%。
    """
    import numpy as np
    flat = bgr.reshape(-1, 3)
    if len(flat) < 4:
        return (240, 240, 240)
    luma = flat.astype("float32") @ np.array([0.114, 0.587, 0.299])
    # 亮字还是暗字，看"哪一侧离中位更远"：只看中位是否 >128 会被背景里的
    # 亮斑带偏（实测 つづきから 被当成暗字画成灰色）。
    lo, mid, hi = (float(np.percentile(luma, 10)), float(np.median(luma)),
                   float(np.percentile(luma, 90)))
    if hi - mid >= mid - lo:
        sel = luma >= np.percentile(luma, 90)
    else:
        sel = luma <= np.percentile(luma, 10)
    px = flat[sel]
    if len(px) < 3:
        return (240, 240, 240)
    got = np.median(px, axis=0)
    # 取到的颜色如果和底色没对比度，等于在绿色背景上写深绿字。
    # 这时按游戏 UI 的常见形态兜底：白字 + 深描边。
    border = np.concatenate([bgr[0, :].reshape(-1, 3), bgr[-1, :].reshape(-1, 3),
                             bgr[:, 0].reshape(-1, 3), bgr[:, -1].reshape(-1, 3)])
    bgl = float(np.median(border.astype("float32") @ np.array(
        [0.114, 0.587, 0.299], dtype="float32")))
    if abs(float(got @ np.array([0.114, 0.587, 0.299])) - bgl) < 40:
        got = np.array([240, 240, 240])
    return tuple(int(v) for v in got)


def _ring_std(bgr, x: int, y: int, w: int, h: int, pad: int = 8) -> float:
    """文字框外一圈的颜色方差。方差大说明它压在两种背景交界处（如天空/草地），
    这种框擦掉之后无论铺色还是 inpaint 都补不回原来的边界。"""
    import numpy as np
    x1, y1 = max(0, x - pad), max(0, y - pad)
    x2, y2 = min(bgr.shape[1], x + w + pad), min(bgr.shape[0], y + h + pad)
    ring = bgr[y1:y2, x1:x2]
    m = np.ones(ring.shape[:2], bool)
    oy1, ox1 = y - y1, x - x1
    m[oy1:oy1 + h, ox1:ox1 + w] = False
    vals = ring[m]
    return float(np.std(vals)) if len(vals) else 0.0


def _stroke_color(color: tuple[int, int, int]) -> tuple[int, int, int]:
    """游戏 UI 文字几乎都有描边：深字配白边、浅字配黑边。"""
    return (245, 245, 245) if sum(color) / 3 < 140 else (18, 18, 18)


def _norm_text(s: str) -> str:
    return re.sub(r"[^\w\u3040-\u30ff\u3400-\u9fff]", "", s or "").lower()


def _vlm_texts(path: Path) -> list[str]:
    """视觉模型认字（没有坐标）。可用时才调用，环境变量可关掉。"""
    import os
    if os.environ.get("TRANSE_TEXTURE_VLM", "1") == "0":
        return []
    try:
        from app.vl_ocr import VlOcrEngine, available
        if not available():
            return []
        eng = VlOcrEngine()
        try:
            raw = eng.recognize_path(str(path), "ocr")
        finally:
            eng.close()
    except Exception:
        return []                    # 视觉引擎起不来就退回 RapidOCR 单独工作
    out: list[str] = []
    for line in (raw or "").splitlines():
        t = line.strip().strip("-—–").strip()
        if t and t not in out:
            out.append(t)
    return out


def _best_text(label: str, texts: list[str]) -> tuple[str, int | None]:
    """在视觉模型的文字列表里给框上的标签找最像的一条。返回 (文字, 下标)。"""
    from difflib import SequenceMatcher
    best_j, best = None, 0.0
    for j, t in enumerate(texts):
        score = SequenceMatcher(None, _norm_text(t), _norm_text(label)).ratio()
        if score > best:
            best_j, best = j, score
    if best_j is not None and best >= 0.45:
        return texts[best_j], best_j
    return label, None


def _parse_box_json(raw: str):
    r"""模型有时给数组、有时只给单个对象，还可能包在 ```json 里。

    直接正则 `\[.*\]` 会把坐标数组当成元素（实测 `'int' object has no
    attribute 'get'`），所以按 JSON 整体解析，再把 dict/list 统一成列表。
    """
    import json
    text = raw or ""
    cands: list[str] = [m.group(1) for m in
                        re.finditer(r"```(?:json)?\s*(.*?)```", text, re.S)]
    cands.append(text)
    for cand in cands:
        for left, right in (("[", "]"), ("{", "}")):
            i, j = cand.find(left), cand.rfind(right)
            if i < 0 or j <= i:
                continue
            try:
                data = json.loads(cand[i:j + 1])
            except Exception:
                continue
            if isinstance(data, dict):
                return [data]
            if isinstance(data, list):
                got = [x for x in data if isinstance(x, dict)]
                if got:
                    return got
    return None


def _qwen_boxes(path: Path) -> list[dict]:
    """用 Qwen3-VL 拿带坐标的文字框（0-1000 归一化 → 像素）。

    PaddleOCR-VL 认字最准但不给框，Qwen3-VL 认字略差却能给 bbox_2d。
    两者配合：框用 Qwen 的，字用 Paddle 的。
    """
    import json
    import os
    if os.environ.get("TRANSE_TEXTURE_VLM", "1") == "0":
        return []
    try:
        from app.vl_ocr import VlOcrEngine, available
        if not available("qwen3-vl-2b"):
            return []
        eng = VlOcrEngine(model_id="qwen3-vl-2b")
        try:
            raw = eng.recognize_path(str(path), BBOX_PROMPT)
        finally:
            eng.close()
    except Exception:
        return []
    items = _parse_box_json(raw)
    if items is None:
        return []
    from PIL import Image
    with Image.open(path) as im:
        W, H = im.size
    out: list[dict] = []
    for it in items if isinstance(items, list) else []:
        box = it.get("bbox_2d") or it.get("bbox")
        if not isinstance(box, list) or len(box) != 4:
            continue
        try:
            x1, y1, x2, y2 = (float(v) for v in box)
        except Exception:
            continue
        px1, py1 = int(x1 / 1000 * W), int(y1 / 1000 * H)
        px2, py2 = int(x2 / 1000 * W), int(y2 / 1000 * H)
        w, h = px2 - px1, py2 - py1
        if w < 4 or h < 4:
            continue
        out.append({"rect": [max(0, px1), max(0, py1), w, h],
                    "text": str(it.get("label") or "").strip()})
    return out


def _font(size: int):
    from PIL import ImageFont

    from ..fonts import system_cjk_font
    got = system_cjk_font()
    if got is None:
        raise RuntimeError("找不到中日韩字体，无法把译文画回贴图")
    path, number = got
    try:
        return ImageFont.truetype(str(path), size, index=number or 0)
    except OSError:
        return ImageFont.truetype(str(path), size)


class TextureAdapter(Adapter):
    name = "texture"
    extensions = _IMAGE_EXT

    def extract(self, path: Path, rel: str) -> tuple[list[Unit], Any]:
        import cv2
        from app.ocr import shared_engine

        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if img is None:
            return [], {"src": str(path), "blocks": []}
        # 三种来源分工：Qwen3-VL 给框（唯一能给 bbox 的），PaddleOCR-VL 给准确的
        # 文字，RapidOCR 作兜底（没有 Qwen 时才用它的框）。
        qboxes = _qwen_boxes(path)
        vlm = _vlm_texts(path)
        used_vlm: set[int] = set()

        if qboxes:
            blocks: list[dict] = qboxes
            for b in blocks:
                text, j = _best_text(b.get("text", ""), vlm)
                b["text"] = text
                if j is not None:
                    used_vlm.add(j)
        else:
            from app.ocr import shared_engine
            raw_blocks = shared_engine().run(img)
            blocks = [{"rect": [int(v) for v in b.rect],
                       "text": (b.text or "").strip()} for b in raw_blocks]
            # 无 Qwen 时退回旧方案：RapidOCR 的框 + 视觉模型的字
            for j, want in enumerate(vlm):
                nw = _norm_text(want)
                best_i, best = -1, 0.0
                for k, b in enumerate(blocks):
                    if b.get("_taken"):
                        continue
                    score = SequenceMatcher(None, nw,
                                            _norm_text(b["text"])).ratio()
                    if score > best:
                        best_i, best = k, score
                if best_i >= 0 and best >= 0.45:
                    blocks[best_i]["text"] = want
                    blocks[best_i]["_taken"] = True
                    used_vlm.add(j)

        units: list[Unit] = []
        saved: list[dict] = []
        for i, b in enumerate(blocks):
            src = (b.get("text") or "").strip()
            if not is_translatable(src):
                continue
            x, y, w, h = (int(v) for v in b["rect"])
            w, h = max(1, w), max(1, h)

            # OCR 框贴着字形核心，抗锯齿边缘常常露在框外（实测留下虚线残影）。
            # 擦除区外扩一圈；原文的位置和字号仍用原始 rect。
            # 日文菜单几乎都带深色描边和投影，全在字形框外。只扩 3px 会留下
            # 半截笔画（实测「は」「つづきから」下半截留在图上）。
            # Qwen 的框常只圈住字形主体，日文描边/叠影在框外 30–50px。
            # 按字高 1.6 倍外扩、封顶 72px：再大就会啃到相邻行和背景装饰。
            # 横竖分开扩：竖向要盖住描边和投影，横向只需盖住向两侧溢出的笔画。
            # 用同一个大 padding 会把相邻的背景装饰（树叶、光斑）一起抹平。
            pad_x = max(10, min(56, int(w * 0.5)))
            pad_y = max(10, min(40, int(h * 0.9)))
            ex1, ey1 = max(0, x - pad_x), max(0, y - pad_y)
            ex2 = min(img.shape[1], x + w + pad_x)
            ey2 = min(img.shape[0], y + h + pad_y)
            color = _text_color(img[y:y + h, x:x + w])
            saved.append({"path": f"ocr[{i}]", "rect": [x, y, w, h],
                          "erase": [ex1, ey1, ex2 - ex1, ey2 - ey1],
                          "text": src, "color": list(color),
                          "stroke": list(_stroke_color(color)),
                          # 大框 + 背景交界 = 自动修不好，留给人工
                          "hard": bool(w * h > 4000 and
                                       _ring_std(img, x, y, w, h) > 60)})
            # 用原文字数估上限，不要用框宽/字高：艺术字的框高包含描边和
            # 装饰，会把「つづきから」这种 5 字菜单算成只能放 3 个汉字，
            # 正常译文直接被 guard 判成超长。CJK 之间 1.6 倍留足余量。
            units.append(Unit(file=rel, path=f"ocr[{i}]", source=src,
                              context=f"贴图 {w}x{h} 框",
                              max_len=max(4, int(len(src.strip()) * 1.6))))
        manual_srcs = [t for j, t in enumerate(vlm) if j not in used_vlm]
        for j, src in enumerate(manual_srcs):
            units.append(Unit(file=rel, path=f"manual[{j}]", source=src,
                              context="贴图文字（视觉模型识别，无坐标）", max_len=None))
        return units, {"src": str(path), "blocks": saved,
                       "manual_srcs": manual_srcs}

    def repack(self, doc: Any, tr: dict[str, str], out: Path) -> int:
        import cv2
        import numpy as np
        from PIL import Image, ImageDraw

        img = cv2.imread(doc["src"], cv2.IMREAD_COLOR)
        if img is None:
            return 0
        blocks = doc.get("blocks", [])
        canvas = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        draw = ImageDraw.Draw(canvas)
        n = 0
        manual: list[str] = []
        for i, blk in enumerate(blocks):
            # 用块自带的下标，不要用 enumerate：非译块会被跳过，
            # 压缩后的下标和 unit 的 ocr[i] 对不上（实测张冠李戴）。
            path = blk.get("path") or f"ocr[{i}]"
            dst = tr.get(path)
            if not dst:
                continue                  # 没译文就保留原图
            x, y, w, h = blk["rect"]
            if blk.get("hard"):
                manual.append(f"{path} {blk.get('text', '')!r} -> {dst!r}")
                continue
            ex, ey, ew, eh = blk.get("erase", [x, y, w, h])
            crop = img[ey:ey + eh, ex:ex + ew]
            if crop.size == 0:
                continue
            # 只擦文字像素，别把整块底色涂掉
            g = _gray(crop).astype("int16")
            base = int(np.median(g))
            mask = (np.abs(g - base) > _DIFF).astype("uint8") * 255
            # 纯色底（多数 UI 面板）直接整块重绘，保证一点残影都不留；
            # 有纹理的底色才只擦文字像素，避免把背景涂平。
            bg = crop[mask == 0]
            if len(bg) and float(np.std(bg)) < 7.0:
                # 纯色底直接铺底色。整块 mask 送 inpaint 没有可参考的邻域，
                # Telea 会乱填，反而更脏。
                patch = np.empty_like(crop)
                patch[:] = np.median(bg, axis=0).astype("uint8")
            else:
                mask = cv2.dilate(mask, np.ones((5, 5), np.uint8), iterations=2)
                patch = cv2.inpaint(crop, mask, 5, cv2.INPAINT_TELEA)
            img[ey:ey + eh, ex:ex + ew] = patch

            size = max(8, int(h * 0.92))
            font = _font(size)
            while size > 8:
                box = draw.textbbox((0, 0), dst, font=font)
                if box[2] - box[0] <= w * 1.08 and box[3] - box[1] <= h * 1.4:
                    break
                size -= 1
                font = _font(size)
            box = draw.textbbox((0, 0), dst, font=font)
            text_w, text_h = box[2] - box[0], box[3] - box[1]
            px = x + max(0, (w - text_w) // 2) - box[0]
            py = y + max(0, (h - text_h) // 2) - box[1]
            # 画布已是从旧 img 转出来的，这里要把擦除结果同步过去
            canvas = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
            draw = ImageDraw.Draw(canvas)
            # 采样和画布通道不同：color/stroke 都是 OpenCV 的 BGR，PIL 要 RGB，
            # 不反转会把橙色画成蓝色（实测 設定 变成亮蓝）。
            draw.text((px, py), dst, font=font,
                      fill=tuple(reversed(blk["color"])),
                      stroke_width=max(1, size // 24),
                      stroke_fill=tuple(reversed(blk.get("stroke", (20, 20, 20)))))
            img = cv2.cvtColor(np.array(canvas), cv2.COLOR_RGB2BGR)
            n += 1
        out.parent.mkdir(parents=True, exist_ok=True)
        for j, src in enumerate(doc.get("manual_srcs", [])):
            dst = tr.get(f"manual[{j}]")
            if dst:
                manual.append(f"manual[{j}] {src!r} -> {dst!r}（无框，需人工定位）")
        if manual:
            (out.parent / (out.stem + ".manual.txt")).write_text(
                "以下贴图文字未能自动回写，需人工处理：\n"
                + "\n".join(manual) + "\n", encoding="utf-8")
        # 统一存 PNG：JPEG 二次压缩会把文字重新糊掉
        Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)).save(out, format="PNG")
        return n
