"""Stock on hand as the warehouse system reports it, per SKU, location and bin.

Day 11 only reads it (the Cin7 client and a recorded page). Day 15 holds it against
TrueMargin's own stock. Units in a damage bin are on hand but not sellable, whatever the
warehouse system calls "available".
"""
from __future__ import annotations

from dataclasses import dataclass

from truemargin.receiving.receipt import DAMAGE_BINS


@dataclass(frozen=True)
class StockLevel:
    sku: str
    location: str
    bin: str
    on_hand: int
    allocated: int
    available: int
    on_order: int
    in_transit: int

    @property
    def sellable(self) -> int:
        return 0 if self.bin.upper() in DAMAGE_BINS else self.available


def on_hand_by_sku(levels: list[StockLevel]) -> dict[str, dict[str, int]]:
    """Per SKU: units on hand, and the part in damage bins."""
    out: dict[str, dict[str, int]] = {}
    for s in levels:
        got = out.setdefault(s.sku, {"on_hand": 0, "damaged": 0, "sellable": 0})
        got["on_hand"] += s.on_hand
        got["sellable"] += s.sellable
        if s.bin.upper() in DAMAGE_BINS:
            got["damaged"] += s.on_hand
    return dict(sorted(out.items()))
