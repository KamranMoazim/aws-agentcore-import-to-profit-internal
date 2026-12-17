"""Units of measure: what the supplier counts in, and what we count in.

Our stock, our costs and our Shopify listings count in each SKU's base unit (``EA``: one thing
a customer buys). A supplier counts in whatever it packs and prices by: pieces, sets, pairs,
cartons, dozens. Only two of those have a size fixed by definition (an each is 1, a dozen is
12). A set, a pair, a pack, a box or a carton holds however many the supplier puts in it, so
its size belongs to the item, and a person confirms it once, on the mapping.

Quantities stay whole numbers. A line's total never changes when it is converted; only the
cost per base unit is derived, as an exact fraction of minor units.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction

from truemargin.money import Money

# Printed unit -> canonical code. "PC" and "PCS" are how Chinese invoices write "each".
ALIASES = {
    "EA": "EA", "EACH": "EA", "PC": "EA", "PCS": "EA", "PCE": "EA", "PIECE": "EA", "PIECES": "EA",
    "UNIT": "EA", "UNITS": "EA", "NOS": "EA", "NO": "EA",
    "SET": "SET", "SETS": "SET",
    "PR": "PR", "PRS": "PR", "PAIR": "PR", "PAIRS": "PR",
    "CTN": "CTN", "CTNS": "CTN", "CARTON": "CTN", "CARTONS": "CTN",
    "BOX": "BOX", "BOXES": "BOX", "BX": "BOX",
    "PK": "PK", "PACK": "PK", "PACKS": "PK", "PKG": "PK",
    "DZ": "DZ", "DOZ": "DZ", "DOZEN": "DZ", "DOZENS": "DZ",
}
# The only units whose size is a definition, not a packing decision.
FIXED = {"EA": 1, "DZ": 12}
# Units that name a container of some number of eaches: the number comes from the item.
VARIABLE = {"SET", "PR", "CTN", "BOX", "PK"}


class UnitError(ValueError):
    pass


def parse_unit(text: str | None) -> str:
    """'PCS' -> 'EA', 'Sets' -> 'SET'. Unknown units are refused, never guessed."""
    if text is None or not text.strip():
        raise UnitError("no unit of measure")
    key = re.sub(r"[^A-Z]", "", text.upper())
    if key not in ALIASES:
        raise UnitError(f"unit {text!r} is not one we know")
    return ALIASES[key]


@dataclass(frozen=True)
class PackHint:
    """A pack size read from a description. A hint for the person confirming, never applied alone."""
    uom: str          # SET, PR, PK or CTN
    count: int        # eaches in one
    evidence: str     # the words it came from


_PACK_PATTERNS = (
    (re.compile(r"\bset\s+of\s+(\d{1,3})\b", re.I), "SET"),
    (re.compile(r"\b(\d{1,3})\s*-?\s*(?:pc|pcs|piece|pieces)\s+set\b", re.I), "SET"),
    (re.compile(r"\b(\d{1,3})\s*(?:pc|pcs|pieces)\s*/\s*set\b", re.I), "SET"),
    (re.compile(r"\bpack\s+of\s+(\d{1,3})\b", re.I), "PK"),
    (re.compile(r"\b(\d{1,3})\s*-?\s*pack\b", re.I), "PK"),
    (re.compile(r"\b(\d{1,3})\s*(?:pc|pcs|pieces)\s*/\s*(?:ctn|carton)\b", re.I), "CTN"),
)


def pack_hint(description: str) -> PackHint | None:
    """'..., set of 2' -> PackHint('SET', 2). 'a pair of ...' -> PackHint('PR', 2)."""
    for pattern, uom in _PACK_PATTERNS:
        m = pattern.search(description or "")
        if m and int(m.group(1)) >= 2:
            return PackHint(uom, int(m.group(1)), m.group(0))
    m = re.search(r"\b(?:a\s+)?pair\s+of\b", description or "", re.I)
    if m:
        return PackHint("PR", 2, m.group(0))
    return None


@dataclass(frozen=True)
class Conversion:
    """One supplier unit holds ``per`` base units. Lives on a confirmed SKU mapping."""
    supplier_uom: str
    per: int

    def __post_init__(self):
        if self.supplier_uom not in FIXED and self.supplier_uom not in VARIABLE:
            raise UnitError(f"{self.supplier_uom!r} is not a canonical unit")
        if not isinstance(self.per, int) or isinstance(self.per, bool) or self.per < 1:
            raise UnitError("a supplier unit holds a whole number of base units, at least 1")
        if self.supplier_uom in FIXED and self.per != FIXED[self.supplier_uom]:
            raise UnitError(f"one {self.supplier_uom} is {FIXED[self.supplier_uom]}, not {self.per}")


def base_quantity(quantity: int, unit_text: str, conv: Conversion) -> int:
    """Supplier quantity in the printed unit -> base units, using the confirmed conversion.

    The printed unit must be the mapping's unit, or a unit fixed by definition (2 DZ of an item
    mapped in eaches is 24). Anything else is refused: '10 CTN' of an item we confirmed in
    pieces says nothing about how many pieces a carton holds.
    """
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
        raise UnitError("quantity must be a whole number, zero or more")
    unit = parse_unit(unit_text)
    if unit == conv.supplier_uom:
        return quantity * conv.per
    if unit in FIXED and conv.supplier_uom == "EA":
        return quantity * FIXED[unit]
    raise UnitError(f"the line is in {unit} but the item was confirmed in {conv.supplier_uom}")


def unit_cost(unit_price: Money, conv: Conversion) -> Fraction:
    """Price per base unit, in minor units, exactly. 42.00 USD a set of 2 -> 2100."""
    return Fraction(unit_price.minor, conv.per)


def line_cost_per_base_unit(line_total: Money, base_qty: int) -> Fraction:
    if base_qty <= 0:
        raise UnitError("no base units to spread the line over")
    return Fraction(line_total.minor, base_qty)


def to_packs(base_qty: int, per: int) -> tuple[int, int]:
    """Base units -> (full packs, loose units). 97 lamps in cartons of 5 -> (19, 2)."""
    if per < 1 or base_qty < 0:
        raise UnitError("pack size must be at least 1 and quantity zero or more")
    return divmod(base_qty, per)
