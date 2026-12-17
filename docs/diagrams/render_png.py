"""Renders each .drawio file in this folder to a .png next to it (2x scale).

    pip install pillow cairosvg
    npm pack aws-icons@3.3.0 && tar xzf aws-icons-3.3.0.tgz
    AWS_ICONS_DIR=package/icons python docs/diagrams/render_png.py

It understands only the shapes that build_diagrams.py writes (AWS4 resource
icons, the client, the AWS Cloud group, notes, dashed boxes, badges and
orthogonal edges), plus the VPC and subnet groups. For a pixel-perfect export, open the .drawio file in
draw.io and use File > Export as > PNG instead.
"""
import io
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import cairosvg
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
ICONS = Path(os.environ.get("AWS_ICONS_DIR", "package/icons"))
S = 2
BORDER = 20
FONT_DIR = Path("/usr/share/fonts/opentype/inter")

SERVICE_SVG = {
    "cognito": "AmazonCognito",
    "secrets_manager": "AWSSecretsManager",
    "lambda": "AWSLambda",
    "ecr": "AmazonElasticContainerRegistry",
    "dynamodb": "AmazonDynamoDB",
    "bedrock_agentcore": "AmazonBedrockAgentCore",
    "bedrock": "AmazonBedrock",
    "cloudwatch_2": "AmazonCloudWatch",
    "codebuild": "AWSCodeBuild",
    "cloudfront": "AmazonCloudFront",
    "simple_storage_service": "AmazonSimpleStorageService",
    "api_gateway": "AmazonAPIGateway",
    "waf": "AWSWAF",
    "eventbridge": "AmazonEventBridge",
    "sns": "AmazonSimpleNotificationService",
    "aurora": "AmazonAurora",
    "rds": "AmazonRDS",
    "key_management_service": "AWSKeyManagementService",
    "cloudformation": "AWSCloudFormation",
    "step_functions": "AWSStepFunctions",
    "simple_email_service": "AmazonSimpleEmailService",
    "textract": "AmazonTextract",
    "systems_manager": "AWSSystemsManager",
    "appconfig": "AWSAppConfig",
    "budgets": "AWSBudgets",
    "sqs": "AmazonSimpleQueueService",
}

GROUP_SVG = {
    "group_aws_cloud_alt": "AWSCloudlogo",
    "group_vpc2": "VirtualprivatecloudVPC",
    "group_private_subnet": "Privatesubnet",
}

_fonts: dict = {}


def font(size: float, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key not in _fonts:
        name = "Inter-Bold.otf" if bold else "Inter-Regular.otf"
        path = FONT_DIR / name
        if not path.exists():
            path = Path("/usr/share/fonts/truetype/liberation") / (
                "LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf")
        _fonts[key] = ImageFont.truetype(str(path), int(size * S))
    return _fonts[key]


def style_of(text: str) -> dict:
    out = {}
    for part in (text or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
        elif part:
            out[part] = "1"
    return out


def svg_icon(name: str, size: int) -> Image.Image:
    if name in ("Client",):
        folder = "resource"
    elif name in GROUP_SVG.values():
        folder = "architecture-group"
    else:
        folder = "architecture-service"
    png = cairosvg.svg2png(url=str(ICONS / folder / f"{name}.svg"), output_width=size, output_height=size)
    return Image.open(io.BytesIO(png)).convert("RGBA")


def runs(html: str) -> list[list[tuple[str, bool]]]:
    """Splits simple HTML into lines of (text, bold) runs."""
    html = html.replace("&nbsp;", " ")
    lines = []
    for raw in re.split(r"<br\s*/?>", html):
        parts, bold = [], False
        for tok in re.split(r"(</?b>)", raw):
            if tok == "<b>":
                bold = True
            elif tok == "</b>":
                bold = False
            elif tok:
                text = re.sub(r"<[^>]+>", "", tok)
                text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
                parts.append((text, bold))
        lines.append(parts)
    return lines


def wrap(lines, size, width, base_bold=False):
    """Wraps run lines to a pixel width; returns lines of (word, bold)."""
    out = []
    for parts in lines:
        words = []
        for text, bold in parts:
            for i, w in enumerate(re.split(r"(\s+)", text)):
                if w:
                    words.append((w, bold or base_bold))
        line, cur = [], 0
        for w, b in words:
            wl = font(size, b).getlength(w)
            if w.isspace():
                if line:
                    line.append((" ", b))
                    cur += font(size, b).getlength(" ")
                continue
            if line and cur + wl > width:
                while line and line[-1][0] == " ":
                    line.pop()
                out.append(line)
                line, cur = [], 0
            line.append((w, b))
            cur += wl
        while line and line[-1][0] == " ":
            line.pop()
        out.append(line)
    return out


def line_width(line, size):
    return sum(font(size, b).getlength(t) for t, b in line)


def draw_text(draw, lines, size, x, y, w, h, align="center", valign="middle", color="#232F3E", bg=None):
    lh = size * 1.25 * S
    total = lh * len(lines)
    if valign == "middle":
        top = y + (h - total) / 2
    elif valign == "top":
        top = y
    else:
        top = y + h - total
    for i, line in enumerate(lines):
        lw = line_width(line, size)
        if align == "center":
            lx = x + (w - lw) / 2
        else:
            lx = x
        ly = top + i * lh
        if bg and lw:
            draw.rectangle([lx - 2 * S, ly, lx + lw + 2 * S, ly + lh], fill=bg)
        for t, b in line:
            draw.text((lx, ly + (lh - size * S) / 2 - 1 * S), t, font=font(size, b), fill=color)
            lx += font(size, b).getlength(t)


def dashed_line(draw, p, q, fill, width, dash=(6, 4)):
    import math
    (x1, y1), (x2, y2) = p, q
    length = math.hypot(x2 - x1, y2 - y1)
    if not length:
        return
    on, off = dash[0] * S, dash[1] * S
    pos = 0.0
    while pos < length:
        end = min(pos + on, length)
        a, b = pos / length, end / length
        draw.line([(x1 + (x2 - x1) * a, y1 + (y2 - y1) * a), (x1 + (x2 - x1) * b, y1 + (y2 - y1) * b)], fill=fill, width=width)
        pos += on + off


def rounded(draw, box, radius, fill, outline, width, dashed=False):
    if not dashed:
        draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)
        return
    draw.rounded_rectangle(box, radius=radius, fill=fill)
    x1, y1, x2, y2 = box
    r = radius
    for p, q in [((x1 + r, y1), (x2 - r, y1)), ((x2, y1 + r), (x2, y2 - r)),
                 ((x2 - r, y2), (x1 + r, y2)), ((x1, y2 - r), (x1, y1 + r))]:
        dashed_line(draw, p, q, outline, width)
    for cx, cy, start in [(x1 + r, y1 + r, 180), (x2 - r, y1 + r, 270), (x2 - r, y2 - r, 0), (x1 + r, y2 - r, 90)]:
        draw.arc([cx - r, cy - r, cx + r, cy + r], start, start + 90, fill=outline, width=width)


class Renderer:
    def __init__(self, path: Path):
        root = ET.parse(path).getroot()
        model = root.find(".//mxGraphModel")
        self.width = int(model.get("pageWidth"))
        self.height = int(model.get("pageHeight"))
        self.cells = model.findall(".//mxCell")
        self.geo = {}
        for c in self.cells:
            g = c.find("mxGeometry")
            if c.get("vertex") == "1" and g is not None and g.get("relative") != "1":
                self.geo[c.get("id")] = tuple(float(g.get(k, 0)) for k in ("x", "y", "width", "height"))
        self.img = Image.new("RGB", (self.width * S, self.height * S), "white")
        self.draw = ImageDraw.Draw(self.img)

    def P(self, x, y):
        return (x * S, y * S)

    def render(self, out: Path):
        vertices = [c for c in self.cells if c.get("vertex") == "1" and c.get("id") in self.geo]
        edges = [c for c in self.cells if c.get("edge") == "1"]
        badges = {c.get("parent"): c for c in self.cells if c.get("vertex") == "1" and c.get("id") not in self.geo}
        icons = []
        for c in vertices:
            st = style_of(c.get("style"))
            shape = st.get("shape", "")
            if shape in ("mxgraph.aws4.resourceIcon", "mxgraph.aws4.client"):
                icons.append(c)
            else:
                self.box(c, st)
        labels = []
        for e in edges:
            labels.append(self.edge(e, badges.get(e.get("id"))))
        for c in icons:
            self.icon(c, style_of(c.get("style")))
        for fn in labels:
            fn()
        self.crop_and_save(out)

    def box(self, c, st):
        x, y, w, h = self.geo[c.get("id")]
        X, Y = self.P(x, y)
        W, H = w * S, h * S
        size = float(st.get("fontSize", 12))
        bold = st.get("fontStyle") == "1"
        lines = runs(c.get("value", ""))
        if st.get("shape") == "mxgraph.aws4.group":
            fill = st.get("fillColor", "none")
            self.draw.rectangle([X, Y, X + W, Y + H], fill=None if fill == "none" else fill,
                                outline=st.get("strokeColor", "#232F3E"), width=S)
            group = st.get("grIcon", "mxgraph.aws4.group_aws_cloud_alt").replace("mxgraph.aws4.", "")
            logo = svg_icon(GROUP_SVG[group], 25 * S)
            self.img.paste(logo, (int(X), int(Y)), logo)
            draw_text(self.draw, wrap(lines, size, W), size, X + 32 * S, Y + 4 * S, W, 18 * S, align="left", valign="middle",
                      color=st.get("fontColor", "#232F3E"))
            return
        if st.get("text") == "1" or "text" in st:
            draw_text(self.draw, wrap(lines, size, W, bold), size, X, Y, W, H, align=st.get("align", "center"),
                      valign="middle", color=st.get("fontColor", "#232F3E"))
            return
        radius = min(W, H) * float(st.get("arcSize", 10)) / 100
        rounded(self.draw, [X, Y, X + W, Y + H], radius, st.get("fillColor", "#FFFFFF"),
                st.get("strokeColor", "#545B64"), S, dashed=st.get("dashed") == "1")
        pad = float(st.get("spacingLeft", 4)) * S
        align = st.get("align", "center")
        draw_text(self.draw, wrap(lines, size, W - 2 * pad, bold), size, X + pad, Y, W - 2 * pad, H, align=align,
                  valign="middle", color=st.get("fontColor", "#232F3E"))

    def icon(self, c, st):
        x, y, w, h = self.geo[c.get("id")]
        X, Y = self.P(x, y)
        if st.get("shape") == "mxgraph.aws4.client":
            im = svg_icon("Client", int(w * S))
        else:
            name = st.get("resIcon", "").replace("mxgraph.aws4.", "")
            im = svg_icon(SERVICE_SVG[name], int(w * S))
        self.img.paste(im, (int(X), int(Y)), im)
        size = float(st.get("fontSize", 12))
        lines = runs(c.get("value", ""))
        wrapped = wrap(lines, size, 10_000)
        width = max(line_width(l, size) for l in wrapped)
        side = st.get("labelPosition", "center")
        if side == "right":
            draw_text(self.draw, wrapped, size, X + w * S + 8 * S, Y, width, h * S, align="left", bg="#FFFFFF")
        elif side == "left":
            for i, line in enumerate(wrapped):
                lw = line_width(line, size)
                lh = size * 1.25 * S
                top = Y + (h * S - lh * len(wrapped)) / 2 + i * lh
                draw_text(self.draw, [line], size, X - 8 * S - lw, top, lw, lh, align="left", bg="#FFFFFF")
        else:
            width += 8 * S
            draw_text(self.draw, wrapped, size, X + w * S / 2 - width / 2, Y + h * S + 3 * S, width,
                      0, align="center", valign="top", bg="#FFFFFF")

    def port(self, cid, fixed, toward):
        x, y, w, h = self.geo[cid]
        if fixed:
            fx, fy = fixed
            pt = (x + w * fx, y + h * fy)
            d = "h" if fx in (0.0, 1.0) and fy not in (0.0, 1.0) else "v"
            return pt, d
        cx, cy = x + w / 2, y + h / 2
        tx, ty = toward
        if abs(tx - cx) * h >= abs(ty - cy) * w:
            return ((x + w if tx > cx else x), cy), "h"
        return (cx, (y + h if ty > cy else y)), "v"

    def edge(self, e, badge):
        st = style_of(e.get("style"))
        src, dst = e.get("source"), e.get("target")
        g = e.find("mxGeometry")
        wps = [(float(p.get("x")), float(p.get("y"))) for p in g.findall("./Array/mxPoint")]

        def center(cid):
            x, y, w, h = self.geo[cid]
            return (x + w / 2, y + h / 2)

        exit_ = (float(st["exitX"]), float(st["exitY"])) if "exitX" in st else None
        entry = (float(st["entryX"]), float(st["entryY"])) if "entryX" in st else None
        first_toward = wps[0] if wps else center(dst)
        last_toward = wps[-1] if wps else center(src)
        (sp, sd) = self.port(src, exit_, first_toward)
        (tp, td) = self.port(dst, entry, last_toward)
        if not wps and not exit_ and not entry:
            sx, sy, sw, sh = self.geo[src]
            tx, ty, tw, th = self.geo[dst]
            if sd == "h" and max(sy, ty) < min(sy + sh, ty + th):
                ymid = (max(sy, ty) + min(sy + sh, ty + th)) / 2
                sp, tp = (sp[0], ymid), (tp[0], ymid)
            if sd == "v" and max(sx, tx) < min(sx + sw, tx + tw):
                xmid = (max(sx, tx) + min(sx + sw, tx + tw)) / 2
                sp, tp = (xmid, sp[1]), (xmid, tp[1])
        pts = [sp] + wps + [tp]
        path = [pts[0]]
        direction = sd
        for i in range(1, len(pts)):
            p, q = path[-1], pts[i]
            if p[0] != q[0] and p[1] != q[1]:
                last = i == len(pts) - 1
                if last and td != direction and len(pts) == 2:
                    path.append((q[0], p[1]) if direction == "h" else (p[0], q[1]))
                elif direction == "h":
                    if last and td == "h":
                        mx = (p[0] + q[0]) / 2
                        path += [(mx, p[1]), (mx, q[1])]
                    else:
                        path.append((q[0], p[1]))
                else:
                    if last and td == "v":
                        my = (p[1] + q[1]) / 2
                        path += [(p[0], my), (q[0], my)]
                    else:
                        path.append((p[0], q[1]))
            path.append(q)
            direction = "v" if path[-1][0] == path[-2][0] else "h"
        px = [self.P(*p) for p in path]
        color = st.get("strokeColor", "#545B64")
        width = int(float(st.get("strokeWidth", 1)) * S)
        arrow = 10 * S
        (ax, ay), (bx, by) = px[-2], px[-1]
        import math
        seg = math.hypot(bx - ax, by - ay) or 1
        ux, uy = (bx - ax) / seg, (by - ay) / seg
        shaft_end = (bx - ux * arrow * 0.8, by - uy * arrow * 0.8)
        draw_pts = px[:-1] + [shaft_end]
        for p, q in zip(draw_pts, draw_pts[1:]):
            if st.get("dashed") == "1":
                dashed_line(self.draw, p, q, color, width)
            else:
                self.draw.line([p, q], fill=color, width=width)
        left = (bx - ux * arrow - uy * arrow * 0.4, by - uy * arrow + ux * arrow * 0.4)
        right = (bx - ux * arrow + uy * arrow * 0.4, by - uy * arrow - ux * arrow * 0.4)
        self.draw.polygon([(bx, by), left, right], fill=color)

        lengths = [math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(px, px[1:])]
        total = sum(lengths)

        def at(frac):
            target, run_ = total * frac, 0.0
            for (p, q), l in zip(zip(px, px[1:]), lengths):
                if run_ + l >= target and l:
                    t = (target - run_) / l
                    return (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
                run_ += l
            return px[-1]

        label = e.get("value", "")
        size = float(st.get("fontSize", 11))

        def later():
            if label:
                lines = wrap(runs(label), size, 10_000)
                w = max(line_width(l, size) for l in lines) + 6 * S
                h = size * 1.25 * S * len(lines)
                cx, cy = at(0.5)
                self.draw.rectangle([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], fill="#FFFFFF")
                draw_text(self.draw, lines, size, cx - w / 2, cy - h / 2, w, h)
            if badge is not None:
                bg = badge.find("mxGeometry")
                frac = (float(bg.get("x", 0)) + 1) / 2
                cx, cy = at(frac)
                r = 11 * S
                self.draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#232F3E", outline="#FFFFFF", width=2 * S)
                text = badge.get("value")
                f = font(11, True)
                tw = f.getlength(text)
                self.draw.text((cx - tw / 2, cy - 11 * S / 2 - 2 * S), text, font=f, fill="#FFFFFF")
        return later

    def crop_and_save(self, out: Path):
        from PIL import ImageChops
        bg = Image.new("RGB", self.img.size, "white")
        box = ImageChops.difference(self.img, bg).getbbox()
        b = BORDER * S
        if box:
            box = (max(box[0] - b, 0), max(box[1] - b, 0), min(box[2] + b, self.img.width), min(box[3] + b, self.img.height))
            self.img = self.img.crop(box)
        self.img.save(out, optimize=True)


def main(names: list[str]) -> None:
    files = [HERE / f"{n}.drawio" for n in names] if names else sorted(HERE.glob("*.drawio"))
    for path in files:
        out = path.with_suffix(".png")
        Renderer(path).render(out)
        print(out.name)


if __name__ == "__main__":
    main(sys.argv[1:])
