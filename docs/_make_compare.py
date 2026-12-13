"""把改动前后的截图拼成一张对照图，方便一眼看差异。"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
BEFORE = ROOT / "data" / "ui_engine_cuda.png"
AFTER = ROOT / "data" / "ui_live.png"
OUT = ROOT / "docs" / "ui-before-after.png"

PAD = 28
GAP = 20
TOP = 64
BG = (10, 12, 16)
FG = (228, 232, 239)
DIM = (139, 148, 163)


def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", size)


def main() -> None:
    a = Image.open(BEFORE).convert("RGB")
    b = Image.open(AFTER).convert("RGB")
    w = PAD * 2 + a.width + GAP + b.width
    h = TOP + max(a.height, b.height) + PAD
    canvas = Image.new("RGB", (w, h), BG)
    canvas.paste(a, (PAD, TOP))
    canvas.paste(b, (PAD + a.width + GAP, TOP))

    d = ImageDraw.Draw(canvas)
    d.text((PAD, 22), "改动前", font=font(24), fill=DIM)
    d.text((PAD + a.width + GAP, 22), "改动后", font=font(24), fill=FG)
    canvas.save(OUT)
    print(OUT, canvas.size)


if __name__ == "__main__":
    main()