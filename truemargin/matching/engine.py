"""Match one PO line: what was ordered, what arrived, what was billed.

Three documents, three people, three numbers:

| Document | Says                         | Written by        |
| -------- | ---------------------------- | ----------------- |
| PO       | what we agreed to buy, at what price | us (buyer)  |
| Receipt  | what was counted into stock  | the warehouse     |
| Invoice  | what the factory wants paid  | the supplier      |

**Three-way** (the default for goods): the invoice is paid only for units that were received,
at the PO price, within tolerance. **Two-way** (PO x invoice): for lines nobody counts into our
warehouse, such as a mould or tooling charge, samples sent by courier, or goods the factory
ships straight to a marketplace warehouse. Choosing two-way for a line is a decision a person
records with a reason; it is never inferred.

Quantities are compared in base units (EA) after the supplier's unit of measure is converted
(day 4). Amounts stay in the line's currency; the dollar limits use a USD equivalent.

Rules, per line:

1. Price is known as soon as the invoice is: the invoice amount against invoiced quantity x
   PO price. A difference is a `price` variance (1% / 50 USD).
2. Billing more than was ordered is a `billed_over_order` variance (quantity rule).
3. Three-way only, against what the warehouse counted:
   - nothing counted, receiving still open: `awaiting_receipt` (normal: under FOB the invoice
     and the B/L copy come weeks before the container);
   - fewer counted than billed, receiving still open: `partial`, no variance yet (pass 1 of 2);
   - fewer counted than billed, receiving closed: `quantity_short`;
   - more counted than billed: `quantity_over` (we got units nobody billed).
   Damage does not reduce the count when the risk was ours in transit (E, F and C terms):
   the factory delivered those units, so the claim is on our insurer or the carrier (day 11
   raised it). Under D terms the seller carried the risk, so damaged units count as not
   delivered.
4. What to pay: units received and billed (never more than either), at the invoice price if
   the price is accepted, else at the PO price. The rest of the invoice is `disputed`.
5. Any variance outside tolerance gives the line that status, and an exception for a person.
   Inside tolerance the line is `matched`, and the variance is still recorded with the rule
   that accepted it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from truemargin import incoterms
from truemargin.matching.rates import RateProvider, to_usd
from truemargin.matching.tolerance import TOLERANCES, Tolerances, Verdict, judge_price, judge_quantity
from truemargin.money import Money

THREE_WAY, TWO_WAY = "three_way", "two_way"

# Status of a line when a variance is outside tolerance, by kind, in order of precedence.
STATUS_FOR = {"not_on_po": "not_on_po", "quantity_short": "short", "quantity_over": "over",
              "billed_over_order": "billed_over_order", "currency": "price_variance", "price": "price_variance"}
QUANTITY_KINDS = ("quantity_short", "quantity_over")


@dataclass(frozen=True)
class PoLine:
    po_number: str
    line_no: int
    supplier_code: str
    item_code: str
    sku: str
    ordered: int                  # base units
    unit_price: Money             # per supplier unit
    base_per_uom: int = 1
    mode: str = THREE_WAY
    incoterm: str = "FOB"

    def __post_init__(self):
        if self.mode not in (THREE_WAY, TWO_WAY):
            raise ValueError(f"match mode {self.mode!r}")
        if self.base_per_uom < 1 or self.ordered < 0:
            raise ValueError("ordered quantity and units per supplier unit must be whole and positive")


@dataclass(frozen=True)
class InvoiceLine:
    document_id: int
    invoice_number: str
    line_no: int
    item_code: str
    quantity: int                 # supplier units
    unit_price: Money
    amount: Money
    invoice_date: date | None = None
    status: str = "extracted"     # the document's own status from day 2

    def as_json(self) -> dict:
        return {"documentId": self.document_id, "invoiceNumber": self.invoice_number, "lineNo": self.line_no,
                "itemCode": self.item_code, "quantity": self.quantity, "unitPrice": str(self.unit_price),
                "amount": str(self.amount), "invoiceDate": self.invoice_date.isoformat() if self.invoice_date else None,
                "status": self.status}


@dataclass(frozen=True)
class Received:
    received: int
    damaged: int = 0
    receipts: tuple[tuple[str, int], ...] = ()    # (warehouse task id, version) of current receipts
    last_received_on: date | None = None


@dataclass(frozen=True)
class LineInputs:
    po: PoLine
    invoices: tuple[InvoiceLine, ...] = ()
    received: Received | None = None
    receiving_closed: bool = False
    recent: tuple[date, ...] = ()       # dates of this supplier's other quantity variances
    order_date: date | None = None


@dataclass(frozen=True)
class Variance:
    kind: str
    quantity: int | None
    amount: Money                 # magnitude, in the line's currency
    amount_usd: Money | None
    percent_bp: int | None        # of the line, rounded half-even, for display
    within_tolerance: bool
    rule: str
    reason: str
    occurred_on: date
    direction: str = ""           # price: invoice_above_po or invoice_below_po

    def key(self, po_number: str, line: int | str) -> str:
        """Stable across re-runs: the same variance on the same line keeps its key (day 13 uses it)."""
        return f"{po_number}:{line}:{self.kind}"

    def as_json(self) -> dict:
        return {"kind": self.kind, "quantity": self.quantity, "amount": _m(self.amount),
                "amountUsd": _m(self.amount_usd) if self.amount_usd else None, "percentBp": self.percent_bp,
                "withinTolerance": self.within_tolerance, "rule": self.rule, "reason": self.reason,
                "occurredOn": self.occurred_on.isoformat(), "direction": self.direction}


@dataclass(frozen=True)
class LineResult:
    po_number: str
    line_no: int | None           # None: billed, but not a line of the PO
    item_code: str
    sku: str
    supplier_code: str
    mode: str
    status: str
    currency: str
    ordered: int
    received: int | None
    damaged: int | None
    invoiced: int
    invoiced_amount: Money
    payable_quantity: int
    payable: Money
    disputed: Money
    accepted_unbilled: int
    variances: tuple[Variance, ...]
    notes: tuple[str, ...] = field(default=())

    @property
    def line_key(self) -> str:
        return str(self.line_no) if self.line_no is not None else f"x-{self.item_code}"

    @property
    def outside(self) -> tuple[Variance, ...]:
        return tuple(v for v in self.variances if not v.within_tolerance)

    def as_json(self) -> dict:
        return {"poNumber": self.po_number, "lineNo": self.line_no, "itemCode": self.item_code, "sku": self.sku,
                "supplierCode": self.supplier_code, "mode": self.mode, "status": self.status,
                "currency": self.currency, "ordered": self.ordered, "received": self.received,
                "damaged": self.damaged, "invoiced": self.invoiced,
                "invoicedAmount": _m(self.invoiced_amount), "payableQuantity": self.payable_quantity,
                "payable": _m(self.payable), "disputed": _m(self.disputed),
                "acceptedUnbilled": self.accepted_unbilled,
                "variances": [v.as_json() for v in self.variances], "notes": list(self.notes)}


def _m(m: Money) -> dict:
    return {"minor": m.minor, "currency": m.currency, "text": str(m)}


def percent_bp(part: int, whole: int) -> int | None:
    if whole <= 0:
        return None
    return int((Decimal(part) * 10000 / Decimal(whole)).quantize(Decimal(1), ROUND_HALF_EVEN))


def _scale(minor: int, num: int, den: int) -> int:
    """minor x num / den, rounded half-even to a minor unit."""
    return int((Decimal(minor) * num / Decimal(den)).quantize(Decimal(1), ROUND_HALF_EVEN))


def risk_ours_in_transit(incoterm: str) -> bool:
    """True unless the seller carried the risk to our door (D terms)."""
    try:
        return incoterms.get(incoterm).group != "D"
    except ValueError:
        return True


def recent_count(dates: tuple[date, ...], as_of: date, window_days: int) -> int:
    """Variances in the window (as_of - window, as_of]."""
    start = as_of - timedelta(days=window_days)
    return sum(1 for d in dates if start < d <= as_of)


def match_line(inp: LineInputs, rates: RateProvider, tol: Tolerances = TOLERANCES) -> LineResult:
    po = inp.po
    cur = po.unit_price.currency
    per = po.base_per_uom
    notes: list[str] = []
    variances: list[Variance] = []

    rec = inp.received
    received = rec.received if rec else None
    damaged = rec.damaged if rec else None
    received_on = rec.last_received_on if rec else None
    invoice_dates = [i.invoice_date for i in inp.invoices if i.invoice_date]
    as_of = received_on or (max(invoice_dates) if invoice_dates else None) or inp.order_date or date(1970, 1, 1)
    price_on = max(invoice_dates) if invoice_dates else as_of

    # ---- what was billed ----------------------------------------------------------------------------
    foreign = [i for i in inp.invoices if i.amount.currency != cur or i.unit_price.currency != cur]
    billed = [i for i in inp.invoices if i not in foreign]
    for i in foreign:
        variances.append(Variance(
            "currency", i.quantity * per, i.amount, None, None, False,
            "currency: the invoice must be in the PO's currency",
            f"invoice {i.invoice_number} line {i.line_no} is in {i.amount.currency}, the PO is in {cur}",
            price_on))
    invoiced = sum(i.quantity for i in billed) * per
    invoiced_amount = sum(i.amount.minor for i in billed)
    at_po_price = sum(i.quantity for i in billed) * po.unit_price.minor
    price_accepted = True
    if billed and invoiced_amount != at_po_price:
        diff = abs(invoiced_amount - at_po_price)
        amount = Money(diff, cur)
        usd = to_usd(amount, price_on, rates)
        v = judge_price(diff, at_po_price, usd, tol.price)
        above = invoiced_amount > at_po_price
        price_accepted = v.within or not above
        variances.append(Variance(
            "price", invoiced, amount, usd, percent_bp(diff, at_po_price), v.within, v.rule,
            v.reason if v.within else f"{v.reason}; invoiced {Money(invoiced_amount, cur)} against "
                                      f"{Money(at_po_price, cur)} at the PO price",
            price_on, "invoice_above_po" if above else "invoice_below_po"))

    def at_billed_price(units: int) -> int:
        if invoiced == 0:
            return 0
        return _scale(invoiced_amount, units, invoiced)

    def at_po(units: int) -> int:
        return _scale(po.unit_price.minor, units, per)

    def quantity_variance(kind: str, diff: int, basis: int, amount_minor: int, on: date, what: str) -> Variance:
        amount = Money(amount_minor, cur)
        usd = to_usd(amount, on, rates)
        prior = recent_count(inp.recent, on, tol.quantity.window_days)
        v: Verdict = judge_quantity(diff, basis, usd, prior, tol.quantity)
        return Variance(kind, diff, amount, usd, percent_bp(diff, basis), v.within, v.rule,
                        f"{what}. {v.reason}", on)

    if invoiced > po.ordered:
        over = invoiced - po.ordered
        variances.append(quantity_variance(
            "billed_over_order", over, po.ordered, at_billed_price(over), price_on,
            f"billed for {invoiced} against {po.ordered} ordered"))
    elif billed and invoiced < po.ordered:
        notes.append(f"{po.ordered - invoiced} of {po.ordered} not billed yet: still open on the order")

    # ---- against what arrived ---------------------------------------------------------------------------
    basis = None
    payable_qty = 0
    accepted_unbilled = 0
    status = None
    if po.mode == TWO_WAY:
        payable_qty = invoiced
        notes.append("two-way: paid against the PO and the invoice, no receipt expected")
        if not billed:
            status = "awaiting_invoice"
    else:
        ours = risk_ours_in_transit(po.incoterm)
        basis = (received or 0) - (0 if ours else (damaged or 0))
        if damaged:
            notes.append(
                f"{damaged} damaged on receipt. " + (
                    f"{po.incoterm}: the risk passed to us before the goods reached our warehouse, so the factory "
                    f"delivered them: a claim on our cargo insurance or the carrier, not a supplier variance"
                    if ours else
                    f"{po.incoterm}: the seller carried the risk to our door, so damaged units count as not delivered"))
        if not billed:
            status = "awaiting_receipt" if basis == 0 else "awaiting_invoice"
            if status == "awaiting_invoice":
                notes.append(f"{basis} received, nothing billed yet: received not invoiced, accrue it at the PO price "
                             f"({Money(at_po(basis), cur)})")
            elif inp.receiving_closed:
                notes.append("receiving closed with nothing counted and nothing billed: cancel the line or chase "
                             "the factory")
        elif basis == 0 and not inp.receiving_closed:
            status = "awaiting_receipt"
            notes.append(f"billed for {invoiced}, nothing counted in yet: the goods are still on their way")
        elif basis < invoiced and not inp.receiving_closed:
            status = "partial"
            notes.append(f"{basis} of {invoiced} counted so far, receiving still open: not a short yet")
            payable_qty = basis
        elif basis < invoiced:
            short = invoiced - basis
            variances.append(quantity_variance(
                "quantity_short", short, invoiced, at_billed_price(short), as_of,
                f"{basis} received against {invoiced} billed, receiving closed: billed for {short} that never arrived"))
            payable_qty = basis
        elif basis > invoiced:
            over = basis - invoiced
            v = quantity_variance(
                "quantity_over", over, invoiced, at_po(over), as_of,
                f"{basis} received against {invoiced} billed: {over} more than the factory billed, worth "
                f"{Money(at_po(over), cur)} at the PO price")
            variances.append(v)
            payable_qty = invoiced
            if v.within_tolerance:
                accepted_unbilled = over
                notes.append(f"pay the invoice for {invoiced}; the {over} extra go into stock at no supplier cost")
        else:
            payable_qty = invoiced

    if any(v.kind == "billed_over_order" and not v.within_tolerance for v in variances):
        payable_qty = min(payable_qty, po.ordered)       # never pay for more than we ordered without a person
    if price_accepted:
        payable = at_billed_price(payable_qty)
    else:
        payable = min(at_po(payable_qty), at_billed_price(payable_qty))
    disputed = max(0, invoiced_amount - payable) if billed else 0

    outside = [v for v in variances if not v.within_tolerance]
    if outside:
        status = next(STATUS_FOR[k] for k in STATUS_FOR if any(v.kind == k for v in outside))
    elif status is None:
        status = "matched"
    return LineResult(
        po_number=po.po_number, line_no=po.line_no, item_code=po.item_code, sku=po.sku,
        supplier_code=po.supplier_code, mode=po.mode, status=status, currency=cur, ordered=po.ordered,
        received=received, damaged=damaged, invoiced=invoiced,
        invoiced_amount=Money(invoiced_amount, cur), payable_quantity=payable_qty,
        payable=Money(payable, cur), disputed=Money(disputed, cur), accepted_unbilled=accepted_unbilled,
        variances=tuple(variances), notes=tuple(notes))


def not_on_po(po_number: str, supplier_code: str, sku: str, lines: tuple[InvoiceLine, ...], per: int = 1) -> LineResult:
    """Billed for an item the PO never ordered. Never accepted alone."""
    first = lines[0]
    cur = first.amount.currency
    amount = Money(sum(i.amount.minor for i in lines if i.amount.currency == cur), cur)
    qty = sum(i.quantity for i in lines) * per
    on = first.invoice_date or date(1970, 1, 1)
    v = Variance("not_on_po", qty, amount, None, None, False, "not on the PO: never accepted alone",
                 f"invoice {first.invoice_number} bills {qty} x {first.item_code}, which {po_number} never ordered", on)
    return LineResult(po_number=po_number, line_no=None, item_code=first.item_code, sku=sku,
                      supplier_code=supplier_code, mode=THREE_WAY, status="not_on_po", currency=cur, ordered=0,
                      received=None, damaged=None, invoiced=qty, invoiced_amount=amount, payable_quantity=0, payable=Money(0, cur),
                      disputed=amount, accepted_unbilled=0, variances=(v,))


def inputs_hash(inp: LineInputs | dict, tol: Tolerances, rates: RateProvider) -> str:
    """Fingerprint of everything a line's result depends on. Same inputs, same result, no new row."""
    body = inp if isinstance(inp, dict) else inputs_json(inp)
    blob = json.dumps({"inputs": body, "tolerances": tol.as_json(), "rates": rates.describe()},
                      sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def inputs_json(inp: LineInputs) -> dict:
    po = inp.po
    return {
        "po": {"poNumber": po.po_number, "lineNo": po.line_no, "supplierCode": po.supplier_code,
               "itemCode": po.item_code, "sku": po.sku, "ordered": po.ordered, "unitPrice": _m(po.unit_price),
               "basePerUom": po.base_per_uom, "mode": po.mode, "incoterm": po.incoterm},
        "invoices": [i.as_json() for i in inp.invoices],
        "received": None if inp.received is None else {
            "received": inp.received.received, "damaged": inp.received.damaged,
            "receipts": [list(r) for r in inp.received.receipts],
            "lastReceivedOn": inp.received.last_received_on.isoformat() if inp.received.last_received_on else None},
        "receivingClosed": inp.receiving_closed,
        "recent": sorted(d.isoformat() for d in inp.recent),
        "orderDate": inp.order_date.isoformat() if inp.order_date else None,
    }
