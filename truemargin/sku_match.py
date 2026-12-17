"""Supplier item code -> our SKU: exact confirmed mapping first, ranked suggestions second.

Three outcomes for every line a supplier sends:

- **exact**: a person confirmed this supplier's code before. The SKU and the unit conversion
  are reused as confirmed, and the line converts to base units.
- **suggested**: no confirmed mapping. The vector search found SKUs whose text is close. They
  are ranked (variants that agree first, then by similarity) and shown to a person. Nothing
  is applied, however close the top one is.
- **unknown**: nothing close enough. A person sets up a new SKU, or maps it by hand.

This module decides nothing on its own and writes nothing: it turns a line, a mapping (if
any) and the search's candidates into a result. Only a person's confirmation creates a
mapping (``db/items_repo.confirm``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from truemargin import item_text, uom
from truemargin.invoices import Check

# Cosine similarity, 0..1. Candidates below MIN_SIMILARITY are not shown. The value is a
# starting point: it was set against the deterministic test embeddings, and needs checking
# against real Titan V2 vectors of your own catalogue (scripts/live_titan.py prints them).
MIN_SIMILARITY = Decimal("0.50")
TOP_K = 3


@dataclass(frozen=True)
class Line:
    """One line as the supplier wrote it, on an invoice, packing list or quote."""
    supplier_code: str
    item_code: str
    description: str
    unit: str
    quantity: int | None = None
    unit_price_minor: int | None = None
    currency: str | None = None


@dataclass(frozen=True)
class Mapping:
    sku: str
    conversion: uom.Conversion
    profile: item_text.Attributes      # what the SKU is known to be: its own text plus confirmed items


@dataclass(frozen=True)
class Candidate:
    """A neighbour from the vector search: the SKU's own text, or an item already confirmed to it."""
    sku: str
    sku_name: str
    similarity: Decimal
    via: str                          # 'sku' or 'supplier_item'
    via_text: str
    profile: item_text.Attributes


@dataclass(frozen=True)
class Suggestion:
    rank: int
    sku: str
    sku_name: str
    similarity: Decimal
    via: str
    via_text: str
    conflicts: tuple[str, ...]

    def as_json(self) -> dict:
        return {"rank": self.rank, "sku": self.sku, "skuName": self.sku_name, "similarity": str(self.similarity),
                "via": self.via, "viaText": self.via_text, "conflicts": list(self.conflicts)}


@dataclass(frozen=True)
class Result:
    status: str                                   # exact | suggested | unknown
    sku: str | None = None
    base_quantity: int | None = None
    cost_per_base_minor: Fraction | None = None
    suggestions: tuple[Suggestion, ...] = ()
    pack: uom.PackHint | None = None
    checks: tuple[Check, ...] = field(default_factory=tuple)

    @property
    def usable(self) -> bool:
        """May stock and cost use this line without a person? Only an exact match with no errors."""
        return self.status == "exact" and self.base_quantity is not None and \
            not any(c.severity == "error" for c in self.checks)


def match(line: Line, mapping: Mapping | None, candidates: list[Candidate]) -> Result:
    attrs = item_text.attributes(line.description)
    pack = uom.pack_hint(line.description)
    if mapping is not None:
        return _exact(line, mapping, attrs)
    checks: list[Check] = []
    try:
        printed = uom.parse_unit(line.unit)
    except uom.UnitError as e:
        printed = None
        checks.append(Check("unknown_unit", "error", str(e), "unit"))
    if pack and printed == "EA":
        checks.append(Check("pack_in_description", "warning",
                            f"the unit is {line.unit!r} but the description says {pack.evidence!r}: confirm whether one "
                            f"{line.unit} is one {pack.uom} of {pack.count} before comparing prices", "description"))
    suggestions = rank(attrs, candidates)
    if not suggestions:
        checks.append(Check("no_similar_sku", "warning",
                            f"{line.item_code} is like nothing in the item master: set up a new SKU or map it by hand",
                            "item_code"))
        return Result("unknown", pack=pack, checks=tuple(checks))
    if all(s.conflicts for s in suggestions):
        checks.append(Check("only_other_variants", "warning",
                            f"every close SKU is a different variant ({suggestions[0].conflicts[0]}): "
                            f"probably a new SKU", "description"))
    return Result("suggested", suggestions=tuple(suggestions), pack=pack, checks=tuple(checks))


def rank(attrs: item_text.Attributes, candidates: list[Candidate], top_k: int = TOP_K,
         min_similarity: Decimal = MIN_SIMILARITY) -> list[Suggestion]:
    """Best neighbour per SKU, above the floor; variants that agree first, then by similarity."""
    best: dict[str, Candidate] = {}
    profiles: dict[str, item_text.Attributes] = {}
    for c in candidates:
        profiles[c.sku] = profiles.get(c.sku, item_text.Attributes()).merge(c.profile)
        if c.similarity < min_similarity:
            continue
        if c.sku not in best or c.similarity > best[c.sku].similarity:
            best[c.sku] = c
    scored = [(item_text.conflicts(attrs, profiles[c.sku]), c) for c in best.values()]
    scored.sort(key=lambda x: (len(x[0]) > 0, -x[1].similarity, x[1].sku))
    return [Suggestion(i + 1, c.sku, c.sku_name, c.similarity, c.via, c.via_text, tuple(conf))
            for i, (conf, c) in enumerate(scored[:top_k])]


def _exact(line: Line, mapping: Mapping, attrs: item_text.Attributes) -> Result:
    checks: list[Check] = []
    base = None
    cost = None
    try:
        if line.quantity is not None:
            base = uom.base_quantity(line.quantity, line.unit, mapping.conversion)
    except uom.UnitError as e:
        checks.append(Check("unit_differs", "error", f"{line.item_code}: {e}", "unit"))
    if base is not None and line.unit_price_minor is not None and line.quantity:
        total = line.unit_price_minor * line.quantity
        cost = Fraction(total, base) if base else None
    drift = item_text.conflicts(attrs, mapping.profile)
    if drift:
        # Factories reuse codes. Same code, different product, is the quiet way stock goes wrong.
        checks.append(Check("description_changed", "error",
                            f"{line.item_code} was confirmed as {mapping.sku}, but this line says "
                            f"{'; '.join(drift)}", "description"))
    return Result("exact", sku=mapping.sku, base_quantity=base, cost_per_base_minor=cost, checks=tuple(checks))


class Invalid(ValueError):
    pass


def lines_from_quote(d: dict) -> tuple[str, str, list[tuple[int, Line]]]:
    """A supplier's quote or price list, as the item API takes it -> (supplier, source ref, lines)."""
    from truemargin.invoices import parse_amount
    from truemargin.money import EXPONENT, Money
    try:
        supplier = str(d["supplier_code"]).strip().upper()
        ref = str(d["quote_number"]).strip()
        currency = str(d["currency"]).strip().upper()
        raw = d["lines"]
    except (KeyError, TypeError) as e:
        raise Invalid(f"missing {e}") from e
    if not isinstance(d.get("currency"), str) or currency not in EXPONENT:
        raise Invalid(f"currency {d.get('currency')!r} is not one we book in")
    if not supplier or not ref or not isinstance(raw, list) or not raw:
        raise Invalid("a quote needs supplier_code, quote_number, currency and at least one line")
    out: list[tuple[int, Line]] = []
    seen: set[int] = set()
    for i, ln in enumerate(raw, start=1):
        try:
            n = int(ln.get("line_no", i))
            qty = ln.get("quantity")
            if qty is not None and (not isinstance(qty, int) or isinstance(qty, bool) or qty < 0):
                raise Invalid(f"line {n}: quantity must be a whole number")
            price = parse_amount(ln["unit_price"]) if ln.get("unit_price") not in (None, "") else None
            minor = Money.of(price, currency).minor if price is not None else None
            code, descr = str(ln["item_code"]).strip(), str(ln.get("description") or "").strip()
        except Invalid:
            raise
        except (KeyError, ValueError, TypeError) as e:
            raise Invalid(f"line {i}: {e}") from e
        if not code or n in seen:
            raise Invalid(f"line {n}: needs an item code and a line number of its own")
        seen.add(n)
        out.append((n, Line(supplier, code, descr, str(ln.get("unit") or ""), qty, minor, currency)))
    return supplier, f"quote:{supplier}:{ref}", out
