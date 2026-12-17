"""A small PDF writer for the documents TrueMargin issues itself (day 13's debit note).

Why not reportlab, which `scripts/make_documents.py` uses for the supplier paperwork? Those
PDFs are made once, on a laptop. A debit note is made in a Lambda, and reportlab imports
Pillow, a compiled package that our no-Docker bundling (`truemargin_stack/bundle.py`)
cannot build for arm64. A debit note needs text, lines and a grey box. PDF can say that in
a few hundred bytes of plain operators, with the two fonts every reader already has
(Helvetica and Helvetica-Bold, never embedded).

Deterministic: no clock, no random ID. The same content gives the same bytes, so the S3
key (the SHA-256 of the file) is the same on a retry.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

A4 = (595.28, 841.89)          # points

# Advance widths in 1/1000 em for ASCII 32..126 (Adobe's standard metrics for the base-14 fonts).
_WIDTHS = {
    "Helvetica": [
        278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556,
        556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278,
        500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469,
        556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500,
        278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584],
    "Helvetica-Bold": [
        278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556,
        556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611, 778, 722, 278,
        556, 722, 611, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584,
        556, 333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611, 611, 611, 389, 556,
        333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584],
}
_FONT_KEY = {"Helvetica": "F1", "Helvetica-Bold": "F2"}


def _ascii(text: str) -> str:
    """Only printable ASCII goes into a page: anything else would need an encoding table."""
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in text)


def width(text: str, size: float, bold: bool = False) -> float:
    table = _WIDTHS["Helvetica-Bold" if bold else "Helvetica"]
    return sum(table[ord(c) - 32] for c in _ascii(text)) * size / 1000


def wrap(text: str, max_width: float, size: float, bold: bool = False) -> list[str]:
    """Greedy word wrap. A word longer than the line is put on its own line, not cut."""
    lines: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for word in para.split():
            trial = f"{cur} {word}" if cur else word
            if cur and width(trial, size, bold) > max_width:
                lines.append(cur)
                cur = word
            else:
                cur = trial
        lines.append(cur)
    return lines


def _escape(text: str) -> str:
    return _ascii(text).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _n(v: float) -> str:
    """Numbers in the content stream: at most 2 decimals, no trailing zeros, never '-0'."""
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


@dataclass
class Page:
    ops: list[str] = field(default_factory=list)

    def text(self, x: float, y: float, s: str, size: float = 9, bold: bool = False, align: str = "left") -> None:
        if align == "right":
            x -= width(s, size, bold)
        elif align == "center":
            x -= width(s, size, bold) / 2
        font = _FONT_KEY["Helvetica-Bold" if bold else "Helvetica"]
        self.ops.append(f"BT /{font} {_n(size)} Tf {_n(x)} {_n(y)} Td ({_escape(s)}) Tj ET")

    def paragraph(self, x: float, y: float, s: str, max_width: float, size: float = 9, bold: bool = False,
                  leading: float | None = None) -> float:
        """Wrapped text from the top line at y; returns the y below the last line."""
        leading = leading or size * 1.35
        for line in wrap(s, max_width, size, bold):
            self.text(x, y, line, size, bold)
            y -= leading
        return y

    def line(self, x1: float, y1: float, x2: float, y2: float, width_pt: float = 0.5, gray: float = 0.55) -> None:
        self.ops.append(f"q {_n(gray)} G {_n(width_pt)} w {_n(x1)} {_n(y1)} m {_n(x2)} {_n(y2)} l S Q")

    def box(self, x: float, y: float, w: float, h: float, fill_gray: float | None = None,
            stroke_gray: float | None = 0.55, width_pt: float = 0.5) -> None:
        parts = ["q"]
        if fill_gray is not None:
            parts.append(f"{_n(fill_gray)} g")
        if stroke_gray is not None:
            parts.append(f"{_n(stroke_gray)} G {_n(width_pt)} w")
        op = "B" if fill_gray is not None and stroke_gray is not None else ("f" if fill_gray is not None else "S")
        parts += [f"{_n(x)} {_n(y)} {_n(w)} {_n(h)} re {op}", "Q"]
        self.ops.append(" ".join(parts))

    def content(self) -> bytes:
        return ("\n".join(self.ops) + "\n").encode("latin-1")


class Document:
    def __init__(self, title: str, author: str, size: tuple[float, float] = A4):
        self.title, self.author, self.size = title, author, size
        self.pages: list[Page] = []

    def page(self) -> Page:
        p = Page()
        self.pages.append(p)
        return p

    def to_bytes(self) -> bytes:
        if not self.pages:
            raise ValueError("a PDF needs at least one page")
        w, h = self.size
        objs: list[bytes] = []

        def add(body: bytes) -> int:
            objs.append(body)
            return len(objs)

        catalog = add(b"")                    # filled in once the page tree's number is known
        pages = add(b"")
        f1 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        f2 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        kids = []
        for p in self.pages:
            data = p.content()
            stream = add(b"<< /Length %d >>\nstream\n" % len(data) + data + b"endstream")
            kids.append(add((f"<< /Type /Page /Parent {pages} 0 R /MediaBox [0 0 {_n(w)} {_n(h)}] "
                             f"/Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> >> "
                             f"/Contents {stream} 0 R >>").encode()))
        objs[catalog - 1] = f"<< /Type /Catalog /Pages {pages} 0 R >>".encode()
        objs[pages - 1] = (f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] "
                           f"/Count {len(kids)} >>").encode()
        info = add(f"<< /Title ({_escape(self.title)}) /Author ({_escape(self.author)}) "
                   f"/Producer (TrueMargin) >>".encode())

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, body in enumerate(objs, start=1):
            offsets.append(len(out))
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        for off in offsets:
            out += f"{off:010d} 00000 n \n".encode()
        doc_id = hashlib.md5(bytes(out)).hexdigest()           # a file identifier, not a security control
        out += (f"trailer\n<< /Size {len(objs) + 1} /Root {catalog} 0 R /Info {info} 0 R "
                f"/ID [<{doc_id}> <{doc_id}>] >>\nstartxref\n{xref}\n%%EOF\n").encode()
        return bytes(out)
