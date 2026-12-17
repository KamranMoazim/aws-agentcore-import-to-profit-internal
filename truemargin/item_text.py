"""What an item description says about the variant: size, colour, plug.

An embedding model reads "linen throw 130x170 oatmeal" and "linen throw 150x200 oatmeal" as
nearly the same thing, and for a search that is right: they are neighbours. For stock and cost
they are different products. So the vector search only finds candidates, and this module
reads the attributes that make two neighbours different variants. A candidate whose size,
colour or plug disagrees with the line is shown with the difference, and ranked below one
that agrees.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

# Colour and finish words, grouped by what they mean on a product page.
COLOURS = {
    "oat": ("oat", "oatmeal"),
    "natural": ("natural", "nature", "nat"),
    "sage": ("sage",),
    "white": ("white", "whitewash", "whitewashed"),
    "black": ("black",),
    "grey": ("grey", "gray"),
    "walnut": ("walnut",),
    "charcoal": ("charcoal",),
    "navy": ("navy",),
    "ivory": ("ivory", "cream"),
    "sand": ("sand",),
    "terracotta": ("terracotta",),
    "rust": ("rust",),
}
_COLOUR_WORD = {w: canon for canon, words in COLOURS.items() for w in words}
PLUGS = {"us": "US", "usa": "US", "uk": "UK", "bs": "UK", "eu": "EU", "euro": "EU", "au": "AU", "aus": "AU"}

_DIMS = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:cm|mm)?\s*[x×*]\s*(\d+(?:\.\d+)?)(?:\s*(?:cm|mm)?\s*[x×*]\s*(\d+(?:\.\d+)?))?"
    r"\s*(cm|mm|in|\")?", re.I)
_SINGLE = re.compile(r"(?<![\d.x×*])(\d+(?:\.\d+)?)\s*(cm|mm)\b(?!\s*[x×*])", re.I)
_PLUG = re.compile(r"\b(us|usa|uk|bs|eu|euro|au|aus)\s*-?\s*plug\b", re.I)


def normalize(text: str) -> str:
    """The text we embed and compare: lower case, sizes written one way, no punctuation noise."""
    t = (text or "").lower().replace("×", "x")
    t = re.sub(r"(\d)\s*(?:cm|mm)?\s*x\s*(?=\d)", r"\1x", t)
    t = re.sub(r"[^a-z0-9x./\- ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _mm(value: str, unit: str | None) -> int:
    factor = {"cm": Decimal(10), "mm": Decimal(1), "in": Decimal("25.4"), '"': Decimal("25.4")}[(unit or "cm").lower()]
    return int((Decimal(value) * factor).to_integral_value(ROUND_HALF_UP))


@dataclass(frozen=True)
class Attributes:
    dims_mm: frozenset[tuple[int, ...]] = field(default_factory=frozenset)   # each sorted, so 170x130 == 130x170
    colours: frozenset[str] = field(default_factory=frozenset)
    plugs: frozenset[str] = field(default_factory=frozenset)

    def merge(self, other: "Attributes") -> "Attributes":
        return Attributes(self.dims_mm | other.dims_mm, self.colours | other.colours, self.plugs | other.plugs)

    def describe(self) -> dict:
        return {"dims_mm": sorted(list(d) for d in self.dims_mm), "colours": sorted(self.colours),
                "plugs": sorted(self.plugs)}


def attributes(text: str) -> Attributes:
    t = (text or "").replace("×", "x")
    dims = set()
    for m in _DIMS.finditer(t):
        parts = [p for p in m.group(1, 2, 3) if p]
        dims.add(tuple(sorted(_mm(p, m.group(4)) for p in parts)))
    for m in _SINGLE.finditer(_DIMS.sub(" ", t)):
        dims.add((_mm(m.group(1), m.group(2)),))
    words = re.findall(r"[a-z]+", t.lower())
    colours = {_COLOUR_WORD[w] for w in words if w in _COLOUR_WORD}
    plugs = {PLUGS[m.group(1).lower()] for m in _PLUG.finditer(t)}
    return Attributes(frozenset(dims), frozenset(colours), frozenset(plugs))


def conflicts(line: Attributes, candidate: Attributes) -> list[str]:
    """Where the line names a variant the candidate is known not to be. Silence is not a conflict:
    a SKU called "Oak side table" with no size does not conflict with a 45x45x58 line."""
    out = []
    if line.dims_mm and candidate.dims_mm and not (line.dims_mm & candidate.dims_mm):
        out.append(f"size {_fmt_dims(line.dims_mm)} vs {_fmt_dims(candidate.dims_mm)}")
    if line.colours and candidate.colours and not (line.colours & candidate.colours):
        out.append(f"colour {'/'.join(sorted(line.colours))} vs {'/'.join(sorted(candidate.colours))}")
    if line.plugs and candidate.plugs and not (line.plugs & candidate.plugs):
        out.append(f"plug {'/'.join(sorted(line.plugs))} vs {'/'.join(sorted(candidate.plugs))}")
    return out


def _fmt_dims(dims: frozenset[tuple[int, ...]]) -> str:
    def one(d):
        return "x".join(f"{v / 10:g}" for v in d) + "cm"
    return " or ".join(sorted(one(d) for d in dims))
