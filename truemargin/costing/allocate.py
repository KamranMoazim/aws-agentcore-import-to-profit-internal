"""Spread one cost over the lines of a shipment, to the cent.

A container's costs don't belong to its units equally. Each cost has a rule (day 9 gives every
freight charge one in `truemargin.freight.charges`):

* **volume**: anything that moves the box (ocean freight, bunker, terminal handling, drayage,
  chassis, demurrage). A 40HC is full by volume long before it is full by weight, so cubic
  metres are what each line took up.
* **weight**: for a cost priced by weight (air freight, an overweight surcharge).
* **value**: insurance, and the fees that are a percent of value (MPF, HMF).
* **quantity**: a cost per unit handled (labelling, a per-piece inspection).
* **exact**: a cost that belongs to some lines only. Duty is the main one: the estimate's duty
  belongs to one SKU, the 7501's to one HTS number. Within those lines it goes by value.
* **entry_line**: the broker's fee is priced per entry, and the work in it is per entry line,
  so each HTS number on the entry takes an equal share, split by value within it.

Rounding is largest remainder (`Money.split`): every line gets the floor of its exact share,
then the cents left over go to the largest remainders. The parts always add up to the cost.
Lines are taken in key order, so the same lines in any order give the same split.

A rule that can't be applied (no packing list, so no volume) falls back: volume to weight to
value, weight to value. The fallback is returned with the split, never applied silently.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from truemargin.money import Money

METHODS = ("volume", "weight", "value", "quantity", "exact", "entry_line")
FALLBACK = {"volume": ("weight", "value"), "weight": ("value",)}
USD = "USD"


class Unallocatable(ValueError):
    """The cost has no line to go to."""


@dataclass(frozen=True)
class Line:
    """One line of goods in the shipment: a PO line, with what the packing list says it took up."""
    key: str                          # "PO-1042/1"
    sku: str
    quantity: int                     # units
    goods: Money                      # USD, what the units cost from the factory
    volume_cm3: int | None = None     # from the packing list; None when there isn't one
    weight_g: int | None = None       # gross
    htsno: str | None = None
    po_number: str | None = None

    def __post_init__(self):
        if self.quantity <= 0:
            raise ValueError(f"{self.key}: quantity must be positive")
        if self.goods.currency != USD:
            raise ValueError(f"{self.key}: goods must be in dollars")


@dataclass(frozen=True)
class Cost:
    """One cost of the shipment, as day 9's cost lines and the 7501 give it."""
    code: str                         # ocean_freight, duty, mpf, ...
    kind: str                         # freight, duty or fee
    method: str
    amount: Money
    state: str = "accrued"            # accrued or actual
    source: str = ""
    sku: str | None = None            # exact: the SKU it belongs to
    htsno: str | None = None          # exact: the HTS number it belongs to (the 7501's duty)
    po_number: str | None = None      # exact: narrows the SKU to one PO
    booked: bool = True               # False for free time that is accrued but not yet invoiced

    def __post_init__(self):
        if self.method not in METHODS:
            raise ValueError(f"{self.code}: unknown method {self.method!r}")
        if self.amount.currency != USD:
            raise ValueError(f"{self.code}: costs are spread in dollars")
        if self.method == "exact" and not (self.sku or self.htsno):
            raise ValueError(f"{self.code}: an exact cost names a SKU or an HTS number")


@dataclass(frozen=True)
class Split:
    method: str                       # the method used, after any fallback
    parts: dict[str, Money]           # line key -> amount
    fallback_from: str | None = None


def _weights(lines: list[Line], method: str) -> list[int] | None:
    if method == "volume":
        w = [ln.volume_cm3 for ln in lines]
    elif method == "weight":
        w = [ln.weight_g for ln in lines]
    elif method == "value":
        w = [ln.goods.minor for ln in lines]
    elif method == "quantity":
        w = [ln.quantity for ln in lines]
    else:
        raise ValueError(method)
    if any(x is None or x < 0 for x in w) or sum(w) == 0:
        return None
    return w


def _by(amount: Money, lines: list[Line], method: str) -> dict[str, Money] | None:
    w = _weights(lines, method)
    if w is None:
        return None
    return dict(zip((ln.key for ln in lines), amount.split(w)))


def _targets(cost: Cost, lines: list[Line]) -> list[Line]:
    out = lines
    if cost.sku:
        out = [ln for ln in out if ln.sku == cost.sku]
    if cost.htsno:
        out = [ln for ln in out if ln.htsno == cost.htsno]
    if cost.po_number:
        narrowed = [ln for ln in out if ln.po_number == cost.po_number]
        out = narrowed or out
    return out


def allocate(cost: Cost, lines: Iterable[Line]) -> Split:
    lines = sorted(lines, key=lambda ln: ln.key)
    if not lines:
        raise Unallocatable(f"{cost.code}: the shipment has no lines")
    if len({ln.key for ln in lines}) != len(lines):
        raise ValueError("line keys must be unique")

    if cost.method == "exact":
        targets = _targets(cost, lines)
        if not targets:
            raise Unallocatable(f"{cost.code}: no line has {cost.sku or cost.htsno}")
        parts = _by(cost.amount, targets, "value") or _by(cost.amount, targets, "quantity")
        return Split("exact", parts)

    if cost.method == "entry_line":
        groups: dict[str, list[Line]] = {}
        for ln in lines:
            groups.setdefault(ln.htsno or f"unclassified:{ln.key}", []).append(ln)
        names = sorted(groups)
        parts: dict[str, Money] = {}
        for name, share in zip(names, cost.amount.split([1] * len(names))):
            parts.update(_by(share, groups[name], "value") or _by(share, groups[name], "quantity"))
        return Split("entry_line", parts)

    parts = _by(cost.amount, lines, cost.method)
    if parts is not None:
        return Split(cost.method, parts)
    for alt in FALLBACK.get(cost.method, ()) + ("quantity",):
        parts = _by(cost.amount, lines, alt)
        if parts is not None:
            return Split(alt, parts, fallback_from=cost.method)
    raise Unallocatable(f"{cost.code}: no basis to spread it on")     # unreachable: quantity is positive
