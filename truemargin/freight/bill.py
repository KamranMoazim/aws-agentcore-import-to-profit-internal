"""The forwarder's bill, read from BDA's fields, and what it says against the accrual.

The bill is checked on its own first: every line's quantity times its rate is its amount, the
lines add up to the total, every line is a charge we know, and it's in dollars. A bill that
doesn't add up is the forwarder's to reissue; nothing is booked from a figure we corrected.

Then it is compared with what was accrued for the shipment, charge by charge:

* a charge the PO's Incoterm puts on the factory (origin THC under FOB) is disputed in full;
* a charge nobody quoted, and a charge billed at another amount than accrued, are differences
  for the AP clerk (a chassis billed for 4 days when the quote assumed 2 is a fact, not an error);
* demurrage and detention are checked against the terminal's dates (day 6), container by
  container, and against the FMC's billing rule: an ocean carrier or terminal has 30 days from
  the day the charges stopped to invoice them, an NVOCC passing them on another 30 from the
  carrier's invoice. Billed later than that, the importer need not pay.

Duty and fees the forwarder advanced are on the bill but are not freight: the 7501 (day 8)
books them. They're kept out of the freight amount and listed separately.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from truemargin.bda import Extraction
from truemargin.freight.charges import BY_CODE, Charge, classify, sellers
from truemargin.invoices import Check, parse_amount, parse_currency, parse_date
from truemargin.money import Money

USD = "USD"
FREE_TIME = ("demurrage", "detention")
NOT_FREIGHT = ("duty_advanced",)
FMC_CARRIER_DAYS = 30          # 46 CFR 541.7: an ocean carrier or terminal invoices within 30 days
FMC_NVOCC_DAYS = 30            # an NVOCC passing a carrier's charge on: 30 more days from that invoice
CONTAINER = re.compile(r"\b([A-Z]{3}[UJZ]\d{7})\b")


@dataclass(frozen=True)
class BillLine:
    line_no: int
    description: str
    code: str                  # the charge (truemargin.freight.charges)
    quantity: Decimal
    unit: Money | None
    amount: Money
    container: str | None = None

    @property
    def charge(self) -> Charge:
        return BY_CODE[self.code]

    def as_dict(self) -> dict:
        return {"lineNo": self.line_no, "description": self.description, "code": self.code,
                "quantity": str(self.quantity), "unit": None if self.unit is None else str(self.unit.as_decimal()),
                "amount": str(self.amount.as_decimal()), "container": self.container}


@dataclass(frozen=True)
class ForwarderBill:
    bill_ref: str
    vendor: str
    bill_date: date
    bl_number: str
    reference: str
    lines: tuple[BillLine, ...]
    total: Money

    @property
    def freight(self) -> Money:
        """What the bill charges for moving the goods: everything but advanced duty."""
        return sum((ln.amount for ln in self.lines if ln.code not in NOT_FREIGHT), Money.zero(USD))

    @property
    def advanced(self) -> Money:
        return sum((ln.amount for ln in self.lines if ln.code in NOT_FREIGHT), Money.zero(USD))

    def as_dict(self) -> dict:
        return {"billRef": self.bill_ref, "vendor": self.vendor, "billDate": self.bill_date.isoformat(),
                "blNumber": self.bl_number, "reference": self.reference, "total": str(self.total.as_decimal()),
                "freight": str(self.freight.as_decimal()), "advanced": str(self.advanced.as_decimal()),
                "lines": [ln.as_dict() for ln in self.lines]}


@dataclass
class Parsed:
    bill: ForwarderBill | None
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.bill is not None and not any(c.severity == "error" for c in self.checks)


def _quantity(text: str | None) -> Decimal | None:
    """'4', '4 days', '1.00', '2 x 40HC' -> Decimal. Empty: one."""
    if text is None or not text.strip():
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)", text)
    if not m:
        raise ValueError(f"quantity {text!r} is not a number")
    return Decimal(m.group(1))


def from_extraction(ex: Extraction) -> Parsed:
    checks: list[Check] = []

    def usd(path: str, required: bool = True) -> Money | None:
        try:
            amt = parse_amount(ex.get(path))
        except ValueError as e:
            checks.append(Check("unreadable_amount", "error", f"{path}: {e}", path))
            return None
        if amt is None:
            if required:
                checks.append(Check("missing_field", "error", f"{path} was not found", path))
            return None
        try:
            return Money.of(amt, USD)
        except ValueError as e:
            checks.append(Check("unreadable_amount", "error", f"{path}: {e}", path))
            return None

    ref = (ex.get("invoice_number") or "").strip().upper()
    if not ref:
        checks.append(Check("missing_field", "error", "the bill has no invoice number", "invoice_number"))
    vendor = (ex.get("vendor_name") or "").strip()
    if not vendor:
        checks.append(Check("missing_field", "error", "the bill has no vendor name", "vendor_name"))
    try:
        billed_on = parse_date(ex.get("invoice_date"))
    except ValueError as e:
        checks.append(Check("unreadable_date", "error", str(e), "invoice_date"))
        billed_on = None
    else:
        if billed_on is None:
            checks.append(Check("missing_field", "error", "the bill has no date", "invoice_date"))
    currency = parse_currency(ex.get("currency")) or USD
    if currency != USD:
        checks.append(Check("not_usd_bill", "error",
                            f"the bill is in {currency}; freight is booked in dollars, so a person converts it",
                            "currency"))

    lines: list[BillLine] = []
    rows = ex.items("line_items")
    if not rows:
        checks.append(Check("no_lines", "error", "no charges were found on the bill", "line_items"))
    for i, row in enumerate(rows):
        base = f"line_items[{i}]"
        desc = (row.get("description") or "").strip()
        charge = classify(desc)
        if charge is None:
            checks.append(Check("unknown_charge", "error",
                                f"line {i + 1} ({desc!r}) is not a charge we know: a person names it",
                                f"{base}.description"))
        amount = usd(f"{base}.amount")
        unit = usd(f"{base}.unit_price", required=False)
        try:
            qty = _quantity(row.get("quantity"))
        except ValueError as e:
            checks.append(Check("unreadable_quantity", "error", f"{base}.quantity: {e}", f"{base}.quantity"))
            qty = None
        qty = Decimal(1) if qty is None else qty
        if amount is not None and unit is not None and Money(int(unit.minor * qty), USD) != amount:
            checks.append(Check("bill_line_mismatch", "error",
                                f"line {i + 1}: {qty} x {unit.as_decimal()} is not {amount.as_decimal()}",
                                f"{base}.amount"))
        m = CONTAINER.search((row.get("container_number") or "") + " " + desc)
        if charge is None or amount is None:
            continue
        lines.append(BillLine(i + 1, desc, charge.code, qty, unit, amount, m.group(1) if m else None))

    total = usd("total_amount")
    if total is not None and len(lines) == len(rows) and rows:
        added = sum((ln.amount for ln in lines), Money.zero(USD))
        if added != total:
            checks.append(Check("bill_total_mismatch", "error",
                                f"the lines add up to {added.as_decimal()}, the bill says {total.as_decimal()}",
                                "total_amount"))
    if any(c.severity == "error" for c in checks) or total is None or billed_on is None:
        return Parsed(None, checks)
    bill = ForwarderBill(ref, vendor, billed_on, re.sub(r"[^A-Z0-9]", "", (ex.get("bl_number") or "").upper()),
                         (ex.get("reference") or "").strip(), tuple(lines), total)
    return Parsed(bill, checks)


# ---- against the accrual ----------------------------------------------------------------------

@dataclass(frozen=True)
class Accrued:
    """One charge as accrued for the shipment (from the quote, or from the terminal's dates)."""
    code: str
    quantity: Decimal
    unit: Money
    amount: Money
    container: str | None = None


@dataclass(frozen=True)
class FreeTimeRecord:
    """Day 6's close-out for one container: what the terminal's dates say is owed."""
    container: str
    demurrage_days: int
    demurrage: Money
    detention_days: int
    detention: Money
    full_out: date | None
    empty_in: date | None

    def days(self, code: str) -> int:
        return self.demurrage_days if code == "demurrage" else self.detention_days

    def amount(self, code: str) -> Money:
        return self.demurrage if code == "demurrage" else self.detention

    def stopped(self, code: str) -> date | None:
        """The day the charge stopped running: the box left the terminal, or the empty came back."""
        return self.full_out if code == "demurrage" else self.empty_in


@dataclass(frozen=True)
class Difference:
    kind: str              # seller_pays | not_quoted | amount_differs | not_billed | free_time_differs |
                           # free_time_billed_late | free_time_check_date | free_time_no_container
    code: str
    message: str
    amount: Money | None   # bill minus accrual (what is in dispute for seller_pays and billed_late)
    container: str | None = None

    def key(self, bill_ref: str) -> str:
        return f"freight:{bill_ref}:{self.kind}:{self.code}" + (f":{self.container}" if self.container else "")

    def as_dict(self) -> dict:
        return {"kind": self.kind, "code": self.code, "message": self.message, "container": self.container,
                "amount": None if self.amount is None else str(self.amount.as_decimal())}


@dataclass
class Comparison:
    billed: Money
    accrued: Money
    advanced: Money
    differences: list[Difference] = field(default_factory=list)

    @property
    def variance(self) -> Money:
        return self.billed - self.accrued

    def as_dict(self) -> dict:
        return {"billed": str(self.billed.as_decimal()), "accrued": str(self.accrued.as_decimal()),
                "variance": str(self.variance.as_decimal()), "advanced": str(self.advanced.as_decimal()),
                "differences": [d.as_dict() for d in self.differences]}


def _usd(m: Money) -> str:
    return f"${m.as_decimal():,.2f}"


def _qty(q: Decimal) -> str:
    return str(q.normalize()) if q == q.to_integral_value() else str(q)


def compare(bill: ForwarderBill, accrued: list[Accrued], *, terms: list[str],
            free_time: dict[str, FreeTimeRecord], final: bool) -> Comparison:
    """Charge by charge. Free time is compared per container with the terminal's record; every
    other charge in total for the shipment. Advanced duty is listed, never compared."""
    freight_lines = [ln for ln in bill.lines if ln.code not in NOT_FREIGHT]
    billed_total = sum((ln.amount for ln in freight_lines), Money.zero(USD))
    # What this bill settles: the departure accrual if it moves the goods, and the free time it
    # charges, per container. Free time it doesn't charge stays accrued for its own bill.
    moves_goods = any(ln.code not in FREE_TIME for ln in freight_lines)
    charged = {(ln.code, ln.container) for ln in freight_lines if ln.code in FREE_TIME}
    accrued = [a for a in accrued if (a.code in FREE_TIME and (a.code, a.container) in charged)
               or (a.code not in FREE_TIME and moves_goods)]
    accrued_total = sum((a.amount for a in accrued), Money.zero(USD))
    out = Comparison(billed_total, accrued_total, bill.advanced)

    by_code: dict[str, list[BillLine]] = {}
    for ln in freight_lines:
        by_code.setdefault(ln.code, []).append(ln)
    acc_by_code: dict[str, list[Accrued]] = {}
    for a in accrued:
        acc_by_code.setdefault(a.code, []).append(a)

    for code, lines in by_code.items():
        amount = sum((ln.amount for ln in lines), Money.zero(USD))
        name = BY_CODE[code].name
        if sellers(code, terms):
            out.differences.append(Difference(
                "seller_pays", code, f"{name} ({_usd(amount)}) is the factory's under {', '.join(sorted(set(terms)))}: "
                "dispute it with the forwarder, or claim it from the factory", amount))
            continue
        if code in FREE_TIME:
            _free_time(out, bill, code, lines, free_time)
            continue
        acc = acc_by_code.get(code)
        if not acc:
            out.differences.append(Difference("not_quoted", code, f"{name} ({_usd(amount)}) was not on the quote",
                                              amount))
            continue
        acc_amount = sum((a.amount for a in acc), Money.zero(USD))
        if amount != acc_amount:
            out.differences.append(Difference("amount_differs", code,
                                              f"{name}: billed {_usd(amount)}, accrued {_usd(acc_amount)} "
                                              f"({_why(lines, acc)})", amount - acc_amount))

    if final:
        for code, acc in acc_by_code.items():
            if code not in by_code and code not in FREE_TIME:
                acc_amount = sum((a.amount for a in acc), Money.zero(USD))
                out.differences.append(Difference("not_billed", code,
                                                  f"{BY_CODE[code].name} was accrued at {_usd(acc_amount)} and is "
                                                  "not on the final bill", Money.zero(USD) - acc_amount))
    return out


def _why(lines: list[BillLine], acc: list[Accrued]) -> str:
    bq = sum((ln.quantity for ln in lines), Decimal(0))
    aq = sum((a.quantity for a in acc), Decimal(0))
    units = {ln.unit for ln in lines if ln.unit is not None}
    aunits = {a.unit for a in acc}
    parts = []
    if bq != aq:
        parts.append(f"{_qty(bq)} billed against {_qty(aq)} quoted")
    if units and units != aunits:
        parts.append(f"rate {', '.join(sorted(_usd(u) for u in units))} against "
                     f"{', '.join(sorted(_usd(u) for u in aunits))} quoted")
    return "; ".join(parts) or "same quantity and rate, different total"


def _free_time(out: Comparison, bill: ForwarderBill, code: str, lines: list[BillLine],
               records: dict[str, FreeTimeRecord]) -> None:
    name = BY_CODE[code].name
    per_box: dict[str | None, list[BillLine]] = {}
    for ln in lines:
        per_box.setdefault(ln.container, []).append(ln)
    for box, box_lines in per_box.items():
        amount = sum((ln.amount for ln in box_lines), Money.zero(USD))
        days = sum((ln.quantity for ln in box_lines), Decimal(0))
        if box is None:
            out.differences.append(Difference(
                "free_time_no_container", code, f"{name} ({_usd(amount)}) names no container: the FMC's rule "
                "has the invoice name it, with the free time and the dates; ask the forwarder for them", amount))
            continue
        rec = records.get(box)
        if rec is None:
            out.differences.append(Difference("free_time_differs", code,
                                              f"{name} on {box}, which has no terminal dates on this shipment",
                                              amount, box))
            continue
        expected = rec.amount(code)
        if amount != expected or days != rec.days(code):
            out.differences.append(Difference(
                "free_time_differs", code, f"{name} on {box}: billed {_qty(days)} days, {_usd(amount)}; the "
                f"terminal's dates give {rec.days(code)} days, {_usd(expected)}", amount - expected, box))
        stopped = rec.stopped(code)
        if stopped is None:
            continue
        late = (bill.bill_date - stopped).days
        if late > FMC_CARRIER_DAYS + FMC_NVOCC_DAYS:
            out.differences.append(Difference(
                "free_time_billed_late", code, f"{name} on {box} stopped running on {stopped} and was billed "
                f"{late} days later, past the FMC's 30 + 30 days: dispute it, the rule says it need not be paid",
                amount, box))
        elif late > FMC_CARRIER_DAYS:
            out.differences.append(Difference(
                "free_time_check_date", code, f"{name} on {box} was billed {late} days after it stopped on "
                f"{stopped}: ask the forwarder for the carrier's invoice date (it has 30 days from that one)",
                None, box))


def final_on(bill: ForwarderBill, empty_in: list[date | None]) -> bool:
    """The freight bill is final once every container's empty is back: nothing more can run, and
    it settles the whole departure accrual. A bill of demurrage and detention alone settles none
    of it (free time is booked when it's invoiced, see ADR 0009)."""
    moves_goods = any(ln.code not in FREE_TIME + NOT_FREIGHT for ln in bill.lines)
    return moves_goods and bool(empty_in) and all(d is not None for d in empty_in)


def fmc_deadline(stopped: date) -> date:
    return stopped + timedelta(days=FMC_CARRIER_DAYS + FMC_NVOCC_DAYS)
