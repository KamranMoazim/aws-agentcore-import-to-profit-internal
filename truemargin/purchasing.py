"""Purchase orders: lines, totals and payment terms, validated before anything is stored.

A PO to a Chinese factory is usually paid by T/T (bank wire) in two parts: a deposit when
the order is confirmed (often 30%) and the balance against a copy of the bill of lading
(often 70%), which proves the goods were loaded before the factory is paid in full.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from enum import Enum

from truemargin import incoterms
from truemargin.incoterms import TitleTransfer
from truemargin.money import EXPONENT, Money

PO_NUMBER = re.compile(r"^PO-\d{4,}$")


class DueEvent(str, Enum):
    ON_ORDER = "on_order"                  # deposit when the factory confirms the PO
    AGAINST_BL_COPY = "against_bl_copy"    # balance when the factory sends the B/L copy
    ON_ARRIVAL = "on_arrival"
    NET_DAYS_AFTER_BL = "net_days_after_bl"


@dataclass(frozen=True)
class PoLine:
    line_no: int
    supplier_item_code: str
    description: str
    quantity: int
    uom: str
    unit_price: Money

    @property
    def total(self) -> Money:
        return self.unit_price.times(self.quantity)


@dataclass(frozen=True)
class PaymentTermSpec:
    """What the PO says: percentages in basis points (3000 = 30%)."""
    kind: str                 # deposit, balance
    percent_bp: int
    due: DueEvent
    net_days: int | None = None


@dataclass(frozen=True)
class Instalment:
    seq: int
    kind: str
    percent_bp: int
    amount: Money
    due: DueEvent
    net_days: int | None = None


@dataclass(frozen=True)
class PurchaseOrder:
    po_number: str
    supplier_code: str
    incoterm: str
    named_place: str
    currency: str
    order_date: date
    lines: tuple[PoLine, ...]
    terms: tuple[PaymentTermSpec, ...]
    title_transfer: TitleTransfer = TitleTransfer.WITH_RISK
    expected_ship_date: date | None = None
    containerized: bool = True
    notes: str = ""

    @property
    def total(self) -> Money:
        total = Money.zero(self.currency)
        for line in self.lines:
            total = total + line.total
        return total

    def instalments(self) -> list[Instalment]:
        """Turn percentages into amounts that add up to the PO total to the cent.

        30% of 13,840.00 is exact, but 30% of 44,300.07 is not; the split uses largest
        remainder so deposit + balance always equals the total.
        """
        parts = self.total.split([t.percent_bp for t in self.terms])
        return [Instalment(i + 1, t.kind, t.percent_bp, amt, t.due, t.net_days)
                for i, (t, amt) in enumerate(zip(self.terms, parts))]

    def on_books_at(self) -> incoterms.Event:
        return incoterms.on_books_at(self.incoterm, self.title_transfer)


@dataclass
class Problems(Exception):
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return "; ".join(self.errors)


def validate(po: PurchaseOrder) -> list[str]:
    """Return warnings; raise Problems if the PO cannot be stored."""
    errors: list[str] = []
    warnings: list[str] = []
    if not PO_NUMBER.match(po.po_number):
        errors.append(f"po_number {po.po_number!r} must look like PO-1042")
    if po.currency not in EXPONENT:
        errors.append(f"currency {po.currency!r} is not supported")
    for adv in incoterms.check(po.incoterm, po.named_place, containerized=po.containerized):
        (errors if adv.level == "error" else warnings).append(f"{adv.code}: {adv.message}")
    if not po.lines:
        errors.append("a PO needs at least one line")
    seen: set[int] = set()
    codes: set[str] = set()
    for line in po.lines:
        if line.line_no in seen:
            errors.append(f"line {line.line_no} appears twice")
        seen.add(line.line_no)
        if line.supplier_item_code in codes:
            warnings.append(f"supplier item {line.supplier_item_code} is on more than one line")
        codes.add(line.supplier_item_code)
        if line.quantity <= 0:
            errors.append(f"line {line.line_no}: quantity must be positive")
        if line.unit_price.minor < 0:
            errors.append(f"line {line.line_no}: unit price cannot be negative")
        if line.unit_price.currency != po.currency:
            errors.append(f"line {line.line_no}: priced in {line.unit_price.currency}, PO is in {po.currency}")
    if sum(t.percent_bp for t in po.terms) != 10000:
        errors.append("payment terms must add up to 100%")
    if any(t.percent_bp <= 0 for t in po.terms):
        errors.append("each payment term needs a positive percentage")
    if po.expected_ship_date and po.expected_ship_date < po.order_date:
        errors.append("expected ship date is before the order date")
    if errors:
        raise Problems(errors, warnings)
    return warnings


# ---- JSON shape used by the API and the fixtures ------------------------------------------

def from_json(d: dict) -> PurchaseOrder:
    try:
        cur = d["currency"]
        return PurchaseOrder(
            po_number=d["po_number"],
            supplier_code=d["supplier_code"],
            incoterm=d["incoterm"].upper(),
            named_place=d.get("named_place", ""),
            currency=cur,
            order_date=date.fromisoformat(d["order_date"]),
            expected_ship_date=date.fromisoformat(d["expected_ship_date"]) if d.get("expected_ship_date") else None,
            title_transfer=TitleTransfer(d.get("title_transfer", "with_risk")),
            containerized=bool(d.get("containerized", True)),
            notes=d.get("notes", ""),
            lines=tuple(PoLine(
                line_no=int(ln["line_no"]),
                supplier_item_code=ln["supplier_item_code"],
                description=ln["description"],
                quantity=int(ln["quantity"]),
                uom=ln.get("uom", "EA"),
                unit_price=Money.of(str(ln["unit_price"]), cur),
            ) for ln in d["lines"]),
            terms=tuple(PaymentTermSpec(
                kind=t["kind"], percent_bp=int(t["percent_bp"]), due=DueEvent(t["due"]),
                net_days=t.get("net_days"),
            ) for t in d["payment_terms"]),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise Problems([f"bad purchase order: {e}"]) from e


def to_json(po: PurchaseOrder) -> dict:
    return {
        "po_number": po.po_number,
        "supplier_code": po.supplier_code,
        "incoterm": po.incoterm,
        "named_place": po.named_place,
        "currency": po.currency,
        "order_date": po.order_date.isoformat(),
        "expected_ship_date": po.expected_ship_date.isoformat() if po.expected_ship_date else None,
        "title_transfer": po.title_transfer.value,
        "containerized": po.containerized,
        "notes": po.notes,
        "lines": [{
            "line_no": ln.line_no, "supplier_item_code": ln.supplier_item_code,
            "description": ln.description, "quantity": ln.quantity, "uom": ln.uom,
            "unit_price": str(ln.unit_price.as_decimal()), "line_total": str(ln.total.as_decimal()),
        } for ln in po.lines],
        "payment_terms": [{
            "kind": t.kind, "percent_bp": t.percent_bp, "due": t.due.value, "net_days": t.net_days,
        } for t in po.terms],
        "total": str(po.total.as_decimal()),
        "instalments": [{
            "seq": i.seq, "kind": i.kind, "amount": str(i.amount.as_decimal()), "due": i.due.value,
        } for i in po.instalments()],
        "on_books_at": po.on_books_at().value,
        "buyer_pays": [c.value for c in incoterms.buyer_costs(po.incoterm)],
    }
