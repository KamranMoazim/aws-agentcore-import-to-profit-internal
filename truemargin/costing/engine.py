"""Every cost of a shipment spread over its lines, then summed per line and per SKU.

    landed cost of a line = goods + its share of each freight charge, duty and fee
    landed cost per unit  = landed cost of the SKU's lines / the SKU's units

A run is an **estimate** while any cost is still accrued (from the quote, the duty estimate or
the terminal's free time dates) and **final** once every cost is an actual bill or the 7501.
The books (day 17) and this agree once the bills are in; until then the run says how much of
it is free time that is accrued here but not yet on the books.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

from truemargin.costing.allocate import USD, Cost, Line, allocate
from truemargin.money import Money

KINDS = ("goods", "freight", "duty", "fee")
ESTIMATE, FINAL = "estimate", "final"
PER_UNIT = Decimal("0.0001")


@dataclass(frozen=True)
class Allocation:
    line_key: str
    sku: str
    code: str                 # "goods" or the cost's code
    kind: str
    method: str
    state: str
    source: str
    amount: Money
    booked: bool = True


@dataclass(frozen=True)
class SkuCost:
    sku: str
    units: int
    goods: Money
    freight: Money
    duty: Money
    fees: Money
    not_on_books: Money       # part of the freight: free time accrued here, not yet invoiced

    @property
    def total(self) -> Money:
        return self.goods + self.freight + self.duty + self.fees

    @property
    def per_unit(self) -> Decimal:
        return (self.total.as_decimal() / self.units).quantize(PER_UNIT, ROUND_HALF_EVEN)

    @property
    def added_per_unit(self) -> Decimal:
        """What getting a unit here cost on top of the factory's price."""
        added = self.total - self.goods
        return (added.as_decimal() / self.units).quantize(PER_UNIT, ROUND_HALF_EVEN)

    def as_dict(self) -> dict:
        d = lambda m: str(m.as_decimal())  # noqa: E731
        return {"sku": self.sku, "units": self.units, "goods": d(self.goods), "freight": d(self.freight),
                "duty": d(self.duty), "fees": d(self.fees), "total": d(self.total),
                "perUnit": str(self.per_unit), "addedPerUnit": str(self.added_per_unit),
                "notOnBooks": d(self.not_on_books)}


@dataclass
class Result:
    basis: str
    allocations: list[Allocation]
    skus: list[SkuCost]
    notes: list[str] = field(default_factory=list)

    def total(self, kind: str | None = None) -> Money:
        return sum((a.amount for a in self.allocations if kind is None or a.kind == kind), Money.zero(USD))

    @property
    def not_on_books(self) -> Money:
        return sum((a.amount for a in self.allocations if not a.booked), Money.zero(USD))

    def sku(self, sku: str) -> SkuCost:
        return next(s for s in self.skus if s.sku == sku)


def basis_of(costs: list[Cost], *, duty_final: bool) -> str:
    """Final when every cost is an actual and the duty is the 7501's."""
    return FINAL if duty_final and costs and all(c.state == "actual" for c in costs) else ESTIMATE


def landed_cost(lines: list[Line], costs: list[Cost], *, duty_final: bool = False) -> Result:
    lines = sorted(lines, key=lambda ln: ln.key)
    by_key = {ln.key: ln for ln in lines}
    allocations: list[Allocation] = []
    notes: list[str] = []
    for ln in lines:
        allocations.append(Allocation(ln.key, ln.sku, "goods", "goods", "exact", "actual", "po", ln.goods))
    fallbacks: dict[tuple[str, str], list[str]] = {}
    for c in sorted(costs, key=lambda c: (c.kind, c.code, c.source, c.sku or "", c.htsno or "")):
        split = allocate(c, lines)
        if split.fallback_from:
            fallbacks.setdefault((split.fallback_from, split.method), []).append(c.code)
        for key, amount in split.parts.items():
            if amount.minor:
                allocations.append(Allocation(key, by_key[key].sku, c.code, c.kind, split.method, c.state,
                                              c.source, amount, c.booked))
    for (was, used), codes in sorted(fallbacks.items()):
        notes.append(f"{', '.join(sorted(set(codes)))}: spread by {used}, not {was}, "
                     f"because a line has no {was} (no packing list?)")

    skus: list[SkuCost] = []
    for sku in sorted({ln.sku for ln in lines}):
        mine = [a for a in allocations if a.sku == sku]
        total = lambda kind: sum((a.amount for a in mine if a.kind == kind), Money.zero(USD))  # noqa: E731
        skus.append(SkuCost(sku, sum(ln.quantity for ln in lines if ln.sku == sku), total("goods"), total("freight"),
                            total("duty"), total("fee"),
                            sum((a.amount for a in mine if not a.booked), Money.zero(USD))))
    return Result(basis_of(costs, duty_final=duty_final), allocations, skus, notes)


def inputs_hash(lines: list[Line], costs: list[Cost], duty_final: bool) -> str:
    """Same inputs, same hash: a recompute that changes nothing makes no new version."""
    payload = {
        "lines": [[ln.key, ln.sku, ln.quantity, ln.goods.minor, ln.volume_cm3, ln.weight_g, ln.htsno]
                  for ln in sorted(lines, key=lambda ln: ln.key)],
        "costs": sorted(json.dumps([c.code, c.kind, c.method, c.amount.minor, c.state, c.source, c.sku, c.htsno,
                                    c.po_number, c.booked]) for c in costs),
        "dutyFinal": duty_final,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
