"""Article covers, 3000x1200 (5:2): the day's diagram on the left, the gist on the right.

    AWS_ICONS_DIR=package/icons python3 docs/articles/make_cover.py 1
"""
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "diagrams"))

import build_diagrams  # noqa: E402
import drawio  # noqa: E402
import render_png  # noqa: E402
from covers_text import COVERS  # noqa: E402

W, H = 3000, 1200
INK, GREY = "#232F3E", "#545B64"
ACCENTS = ["#ED7100", "#C7254E", "#0F9D58"]
REPO = "github.com/KamranMoazim/aws-agentcore-import-to-profit"


def bare_diagram(day: int) -> Image.Image:
    with tempfile.TemporaryDirectory() as tmp:
        drawio.OUT = Path(tmp)
        path = build_diagrams.DAYS[day](bare=True)
        out = Path(tmp) / "d.png"
        render_png.Renderer(path).render(out)
        return Image.open(out).convert("RGB")


def text(draw, xy, s, size, bold=False, fill=INK):
    draw.text(xy, s, font=render_png.font(size / render_png.S, bold), fill=fill)


def cover(day: int) -> Path:
    c = COVERS[day]
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)

    diagram = bare_diagram(day)
    box_w, box_h = 1800, 1040
    scale = min(box_w / diagram.width, box_h / diagram.height)
    diagram = diagram.resize((int(diagram.width * scale), int(diagram.height * scale)), Image.LANCZOS)
    img.paste(diagram, (40 + (box_w - diagram.width) // 2, (H - diagram.height) // 2))

    x = 1880
    text(draw, (x, 60), f"TrueMargin {day}/30", 96, True)
    text(draw, (x, 190), c["subtitle"], 38, fill=GREY)
    y = 270
    for (heading, bullets), accent in zip(c["panels"], ACCENTS):
        h = 90 + 56 * len(bullets)
        draw.rounded_rectangle([x, y, W - 50, y + h], radius=18, fill="#F4F5F7")
        draw.rectangle([x, y, x + 8, y + h], fill=accent)
        text(draw, (x + 34, y + 22), heading, 46, True)
        for i, b in enumerate(bullets):
            by = y + 92 + 56 * i
            draw.ellipse([x + 36, by + 16, x + 50, by + 30], fill=accent)
            text(draw, (x + 70, by), b, 38)
        y += h + 26
    text(draw, (W - 50 - draw.textlength(REPO, font=render_png.font(36 / render_png.S)), H - 80), REPO, 36, fill=GREY)
    out = HERE / "covers" / f"cover-{day:02d}.png"
    out.parent.mkdir(exist_ok=True)
    img.save(out, optimize=True)
    return out


if __name__ == "__main__":
    for d in [int(a) for a in sys.argv[1:]] or sorted(COVERS):
        print(cover(d).name)
