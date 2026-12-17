"""A warehouse receipt: what was counted into stock, on which day, in which bin.

The warehouse books each count against a bin. A damaged carton is still received (it is
here, it is ours under FOB, and someone has to claim for it), but it goes to a damage bin
such as QUARANTINE, not to a pick face. So "damaged" is not a flag the warehouse system
sets: it is where the units were put. `DAMAGE_BINS` is that convention, agreed with the
3PL.

A receipt is identified by the warehouse system's own id (Cin7's TaskID) and fingerprinted
by its content: the hash covers the counts, bins, SKUs, date and purchase, and nothing the
warehouse system changes on its own (last-updated stamps, names, line order). The same
receipt posted twice has the same hash and is stored once.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

DAMAGE_BINS = frozenset({"QUARANTINE", "DAMAGED", "DMG"})


class BadReceipt(ValueError):
    pass


def parse_quantity(value) -> int:
    """A count of units. Decimal or int or text; never float; never a fraction of a unit."""
    if isinstance(value, bool) or value is None:
        raise BadReceipt(f"quantity {value!r} is not a number")
    if isinstance(value, float):
        raise BadReceipt("quantities are read as Decimal, never float")
    try:
        d = Decimal(str(value).strip())
    except Exception as e:  # decimal.InvalidOperation
        raise BadReceipt(f"quantity {value!r} is not a number") from e
    if not d.is_finite() or d != d.to_integral_value():
        raise BadReceipt(f"quantity {value} is not a whole number of units")
    if d < 0:
        raise BadReceipt(f"quantity {value} is negative")
    return int(d)


def split_location(location: str) -> tuple[str, str]:
    """'Harborview 3PL - Newark: QUARANTINE' -> ('Harborview 3PL - Newark', 'QUARANTINE')."""
    loc, sep, bin_ = (location or "").rpartition(":")
    if not sep:
        return (location or "").strip(), ""
    return loc.strip(), bin_.strip().upper()


@dataclass(frozen=True)
class Count:
    """One line as the warehouse booked it: so many units of a SKU into one bin."""
    sku: str
    quantity: int
    bin: str = ""
    batch: str = ""
    supplier_sku: str = ""

    @property
    def damaged(self) -> bool:
        return self.bin.upper() in DAMAGE_BINS


@dataclass(frozen=True)
class ReceiptLine:
    """One SKU on a receipt: everything counted in, the part that went to a damage bin."""
    sku: str
    received: int
    damaged: int
    supplier_sku: str = ""

    @property
    def accepted(self) -> int:
        return self.received - self.damaged


@dataclass(frozen=True)
class Receipt:
    source: str                 # 'cin7'
    task_id: str                # the warehouse system's id for this receipt
    purchase_id: str            # the warehouse system's id for the purchase
    po_number: str              # our PO, as the warehouse keyed it
    warehouse: str
    received_on: date
    counts: tuple[Count, ...]
    external_updated_at: datetime | None = field(default=None, compare=False)

    def __post_init__(self):
        if not self.counts:
            raise BadReceipt(f"receipt {self.task_id} has no lines")
        for c in self.counts:
            if c.quantity < 0:
                raise BadReceipt(f"{c.sku}: negative quantity")

    @property
    def lines(self) -> tuple[ReceiptLine, ...]:
        """Counts added up per SKU, in SKU order."""
        out: dict[str, list[int]] = {}
        supplier: dict[str, str] = {}
        for c in self.counts:
            got = out.setdefault(c.sku, [0, 0])
            got[0] += c.quantity
            if c.damaged:
                got[1] += c.quantity
            if c.supplier_sku:
                supplier.setdefault(c.sku, c.supplier_sku)
        return tuple(ReceiptLine(sku, r, d, supplier.get(sku, "")) for sku, (r, d) in sorted(out.items()))

    def canonical(self) -> dict:
        """What the receipt says, with nothing the warehouse system changes by itself."""
        return {
            "source": self.source, "task_id": self.task_id, "purchase_id": self.purchase_id,
            "po_number": self.po_number, "warehouse": self.warehouse,
            "received_on": self.received_on.isoformat(),
            "counts": sorted([c.sku, c.bin, c.batch, c.quantity] for c in self.counts),
        }

    @property
    def content_hash(self) -> str:
        blob = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()
