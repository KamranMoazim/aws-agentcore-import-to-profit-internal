"""What arrived against what was announced, per SKU.

The advance shipping notice (ASN) for a container is its packing lists: what the factories
say they put in the box. For each SKU there are two announced figures:

- `stated`: the quantity column, which is what the factory invoices and what the PO ordered;
- `packed`: cartons x units per carton, which is what the cartons should hold (day 3).

The receipt adds the counted figure. Three numbers, and the differences mean different
things to different people:

| received vs announced            | code              | whose problem                       |
| -------------------------------- | ----------------- | ----------------------------------- |
| equals packed, below stated      | short_packed      | supplier: billed for units never packed (debit note, day 13) |
| below packed                     | short_in_transit  | whoever held the risk in transit (FOB: us, so insurance or carrier) |
| above stated                     | over              | buyer: pay for what was ordered or for what came (day 12 tolerance) |
| any units in a damage bin        | damaged           | whoever held the risk (FOB: us), claimed within the notice window |
| SKU nobody announced             | not_on_asn        | ops: wrong cartons, or a mapping gap |

Quantity findings wait until the warehouse closes the purchase (receiving is often done in
passes: a short after pass 1 of 2 is not a short). Damage is reported as soon as it is
counted, because claims have deadlines.

Nothing here decides. It records the facts, with the money they put at stake at the PO
price, and says who should look. Day 12 holds them against the invoice with tolerances.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from truemargin import incoterms
from truemargin.money import Money
from truemargin.receiving.receipt import Receipt

# Under COGSA (46 U.S.C. 30701 note, sec. 3(6)) damage that is not apparent must be notified
# to the carrier within 3 days of delivery, or the receipt counts as proof the goods arrived
# in good order. Cargo policies carry their own notice clauses. Either way: days, not weeks.
CLAIM_NOTICE_DAYS = 3


@dataclass(frozen=True)
class AsnLine:
    po_number: str
    supplier_code: str
    item_code: str
    sku: str
    stated: int
    packed: int
    unit_price: Money | None = None
    incoterm: str = "FOB"


@dataclass(frozen=True)
class SkuRow:
    po_number: str
    sku: str
    item_code: str
    stated: int
    packed: int
    received: int
    damaged: int
    status: str            # awaiting, receiving, closed

    @property
    def accepted(self) -> int:
        return self.received - self.damaged

    def as_json(self) -> dict:
        return {"poNumber": self.po_number, "sku": self.sku, "itemCode": self.item_code, "stated": self.stated,
                "packed": self.packed, "received": self.received, "damaged": self.damaged,
                "accepted": self.accepted, "status": self.status}


@dataclass(frozen=True)
class Finding:
    code: str
    po_number: str
    sku: str
    quantity: int
    percent_bp: int | None        # of the stated quantity, in basis points
    amount: Money | None          # quantity x PO unit price
    owner_role: str
    raise_exception: bool         # True: nobody downstream will see it unless we raise it now
    message: str

    def as_json(self) -> dict:
        return {"code": self.code, "poNumber": self.po_number, "sku": self.sku, "quantity": self.quantity,
                "percentBp": self.percent_bp,
                "amount": None if self.amount is None else {"minor": self.amount.minor,
                                                            "currency": self.amount.currency},
                "ownerRole": self.owner_role, "raiseException": self.raise_exception, "message": self.message}


@dataclass(frozen=True)
class Report:
    shipment_ref: str
    rows: tuple[SkuRow, ...]
    findings: tuple[Finding, ...]

    def as_json(self) -> dict:
        return {"shipmentRef": self.shipment_ref, "skus": [r.as_json() for r in self.rows],
                "findings": [f.as_json() for f in self.findings]}


def percent_bp(part: int, whole: int) -> int | None:
    if whole <= 0:
        return None
    q = (Decimal(part) * 10000 / Decimal(whole)).quantize(Decimal(1), ROUND_HALF_EVEN)
    return int(q)


def _risk_is_ours(incoterm: str) -> tuple[bool, str]:
    """Did the risk of loss pass to us before the goods reached our warehouse?"""
    try:
        term = incoterms.get(incoterm)
    except ValueError:
        return True, f"{incoterm} is not an Incoterm we know; assume the risk was ours"
    if term.group == "D":
        return False, f"{term.code}: the seller carried the risk to destination"
    where = term.risk_passes.value.replace("_", " ")
    return True, f"{term.code}: the risk passed to us when the goods were {where}"


def compare(shipment_ref: str, asn: list[AsnLine], receipts: list[Receipt], closed_pos: set[str]) -> Report:
    """Hold the current receipts of a shipment against its ASN, per PO and SKU."""
    announced: dict[tuple[str, str], list] = {}
    for a in asn:
        key = (a.po_number, a.sku)
        if key in announced:
            got = announced[key]
            got[0] += a.stated
            got[1] += a.packed
        else:
            announced[key] = [a.stated, a.packed, a]
    counted: dict[tuple[str, str], list[int]] = {}
    for r in receipts:
        for ln in r.lines:
            got = counted.setdefault((r.po_number, ln.sku), [0, 0])
            got[0] += ln.received
            got[1] += ln.damaged

    rows: list[SkuRow] = []
    findings: list[Finding] = []
    for key in sorted(set(announced) | set(counted)):
        po, sku = key
        received, damaged = counted.get(key, [0, 0])
        closed = po in closed_pos
        if key not in announced:
            rows.append(SkuRow(po, sku, "", 0, 0, received, damaged, "closed" if closed else "receiving"))
            findings.append(Finding(
                "not_on_asn", po, sku, received, None, None, "ops", True,
                f"{received} x {sku} counted in against {po}, but no packing list for {po} announces it: "
                f"wrong cartons, another PO's goods, or an item not mapped to a SKU yet"))
            continue
        stated, packed, line = announced[key]
        status = "closed" if closed else ("receiving" if received else "awaiting")
        rows.append(SkuRow(po, sku, line.item_code, stated, packed, received, damaged, status))
        price = line.unit_price

        def money(q: int) -> Money | None:
            return price.times(q) if price is not None else None

        ours, why = _risk_is_ours(line.incoterm)
        if damaged:
            claim = ("a claim on our cargo insurance or the carrier, not a debit to the supplier" if ours
                     else "a claim against the supplier")
            findings.append(Finding(
                "damaged", po, sku, damaged, percent_bp(damaged, stated), money(damaged), "ops", True,
                f"{damaged} of {received} {sku} received damaged into a damage bin. {why}, so this is {claim}. "
                f"Note it on the delivery receipt and notify within {CLAIM_NOTICE_DAYS} days"))
        if not closed:
            continue                    # a short after pass 1 of 2 is not a short
        if received < packed:
            missing = packed - received
            findings.append(Finding(
                "short_in_transit", po, sku, missing, percent_bp(missing, stated), money(missing), "ops", True,
                f"{packed} {sku} were packed (cartons x units) but {received} were counted in: "
                f"{missing} lost between the factory and our dock. {why}"))
        short = stated - max(received, packed)
        if short > 0:
            findings.append(Finding(
                "short_packed", po, sku, short, percent_bp(short, stated), money(short), "ap_clerk", False,
                f"{received} {sku} received against {stated} on the packing list and invoice, and the "
                f"cartons were packed for {packed}: the factory shipped {short} fewer than it billed. "
                f"That is the supplier's, whatever the Incoterm"))
        if received > stated:
            over = received - stated
            findings.append(Finding(
                "over", po, sku, over, percent_bp(over, stated), money(over), "ap_clerk", False,
                f"{received} {sku} received against {stated} on the packing list (cartons packed for "
                f"{packed}): {over} more than announced. Paying for {stated} or for {received} is a "
                f"tolerance call"))
    return Report(shipment_ref, tuple(rows), tuple(findings))
