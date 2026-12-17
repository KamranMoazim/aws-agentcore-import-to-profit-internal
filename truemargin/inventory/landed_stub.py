"""Landed cost per SKU for a received shipment: a STAND-IN until day 10.

Day 10 builds the landed cost engine (costing.landed_cost_run / _allocation / _unit, versioned,
each cost by its own method). Day 14 needs a landed cost to value receipts now, so this file
does the minimum, the way day 10 will, with the inputs that exist today:

- **Goods**: what we pay the factory for what we keep, from the three-way match (day 12):
  the invoice less what we claim back on a debit note (day 13). Yuan are converted at the ECB
  rate on the invoice date (day 18's rates), the rate the goods went onto the books at.
- **Freight**: the forwarder's quote, spread by packed volume (CBM) over every SKU in the
  shipment. Until day 9 stores quotes and accruals, a fixed table of example rates stands in.
- **Duty**: day 8's departure estimate, exactly per SKU (duty is per HTS line). MPF and HMF are
  per entry, spread by entered value. Where day 8 has no line, a flat stand-in rate by value.

Within a SKU, the cost is spread over all units received, then split by units between the
accepted ones (valued) and the damaged ones (quarantine: they wait for the insurance or
carrier claim and stay out of the average).

Every result says where each part came from (`basis`), so a reader can tell a real number from
a stand-in. Replace `estimate` with day 10's landed_cost_unit and delete this file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Mapping

from truemargin import ledger
from truemargin.duty import fees
from truemargin.margin import allocate
from truemargin.money import Money

USD = "USD"

# Illustrative Yantian to Newark rates, Q4 2026 (USD). Day 9 replaces them with the
# forwarder's quote and accrual per shipment.
FCL_PER_CONTAINER = {"40HC": Money.of("4200.00", USD), "40GP": Money.of("3900.00", USD),
                     "20GP": Money.of("2600.00", USD)}
LCL_PER_CBM = Money.of("135.00", USD)
LCL_MINIMUM_CBM = Decimal("1")
LCL_FIXED = Money.of("185.00", USD)            # CFS handling and documentation at both ends
STUB_DUTY_BP = 2500                             # only where day 8 has no line for the SKU


class NotReady(Exception):
    """An input the estimate needs is not there yet (no rate, no match)."""


@dataclass(frozen=True)
class SkuLine:
    sku: str
    received: int
    damaged: int
    goods: Money | None             # what we pay for what we keep, invoice currency (None: not received yet)
    volume: Decimal                 # m3 as packed
    invoice_date: date | None = None
    duty: Money | None = None       # day 8's estimate for the SKU, USD
    entered: Money | None = None    # entered value for the fees spread, USD

    @property
    def accepted(self) -> int:
        return self.received - self.damaged


@dataclass(frozen=True)
class Shipment:
    ref: str
    mode: str                       # FCL or LCL
    lines: tuple[SkuLine, ...]
    entry_date: date
    container_type: str | None = None
    container_count: int = 1
    rates: Mapping[str, Decimal] = field(default_factory=dict)   # foreign units per 1 USD
    rate_dates: Mapping[str, date] = field(default_factory=dict)
    freight: Money | None = None    # a quote, when there is one
    fees: Money | None = None       # MPF + HMF from day 8, when there is one


@dataclass(frozen=True)
class Landed:
    sku: str
    received: int
    damaged: int
    goods: Money
    freight: Money
    duty: Money
    fees: Money
    accepted_minor: int
    quarantine_minor: int
    volume: Decimal
    entered: Money
    basis: dict

    @property
    def accepted(self) -> int:
        return self.received - self.damaged

    @property
    def total(self) -> Money:
        return self.goods + self.freight + self.duty + self.fees

    def as_dict(self) -> dict:
        return {"sku": self.sku, "received": self.received, "damaged": self.damaged, "accepted": self.accepted,
                "goods": str(self.goods.as_decimal()), "freight": str(self.freight.as_decimal()),
                "duty": str(self.duty.as_decimal()), "fees": str(self.fees.as_decimal()),
                "total": str(self.total.as_decimal()),
                "accepted_value": str(Money(self.accepted_minor, USD).as_decimal()),
                "quarantine_value": str(Money(self.quarantine_minor, USD).as_decimal()),
                "basis": self.basis}


def quote(s: Shipment) -> tuple[Money, str]:
    if s.freight is not None:
        return s.freight, "quote"
    if s.mode == "FCL":
        if s.container_type not in FCL_PER_CONTAINER:
            raise NotReady(f"{s.ref}: no freight rate for a {s.container_type} container")
        return FCL_PER_CONTAINER[s.container_type].times(s.container_count), "stub FCL rate"
    cbm = max(sum((ln.volume for ln in s.lines), Decimal(0)), LCL_MINIMUM_CBM)
    per = (Decimal(LCL_PER_CBM.minor) * cbm).quantize(Decimal(1), "ROUND_HALF_UP")
    return Money(int(per), USD) + LCL_FIXED, "stub LCL rate"


def goods_usd(s: Shipment, ln: SkuLine) -> tuple[Money, str]:
    if ln.goods is None:
        raise NotReady(f"{s.ref} {ln.sku}: no payable amount from the match yet")
    if ln.goods.currency == USD:
        return ln.goods, "match payable"
    rate = s.rates.get(ln.goods.currency)
    if rate is None:
        raise NotReady(f"{s.ref} {ln.sku}: no {ln.goods.currency} rate for {ln.invoice_date}")
    when = s.rate_dates.get(ln.goods.currency, ln.invoice_date)
    return ledger.to_functional(ln.goods, rate), f"match payable {ln.goods.as_decimal()} {ln.goods.currency} at {rate} ({when})"


def estimate(s: Shipment) -> dict[str, Landed]:
    """Landed cost per SKU received, every part adding up to the cent.

    Lines not received or not matched yet (no goods amount) still take their share of freight
    and fees, so a SKU's cost does not depend on which receiving pass came first; they get no
    result."""
    if not any(ln.received for ln in s.lines):
        raise NotReady(f"{s.ref}: nothing to cost")
    if len({ln.sku for ln in s.lines}) != len(s.lines):
        raise ledger.Invalid(f"{s.ref}: one line per SKU")
    goods = {ln.sku: goods_usd(s, ln) for ln in s.lines if ln.received and ln.goods is not None}
    freight, freight_basis = quote(s)
    freight_by = allocate(freight, {ln.sku: ln.volume for ln in s.lines}) if any(ln.volume for ln in s.lines) \
        else allocate(freight, {ln.sku: ln.received for ln in s.lines})
    entered = {ln.sku: ln.entered or (goods[ln.sku][0] if ln.sku in goods else Money.zero(USD)) for ln in s.lines}
    duty, duty_basis = {}, {}
    for ln in s.lines:
        if ln.duty is not None:
            duty[ln.sku], duty_basis[ln.sku] = ln.duty, "day 8 estimate"
        else:
            cents = (Decimal(entered[ln.sku].minor) * STUB_DUTY_BP / 10_000).quantize(Decimal(1), "ROUND_HALF_UP")
            duty[ln.sku], duty_basis[ln.sku] = Money(int(cents), USD), f"stub {STUB_DUTY_BP / 100:g}% of value"
    total_entered = sum((m for m in entered.values()), Money.zero(USD))
    if s.fees is not None:
        fee_total, fee_basis = s.fees, "day 8 estimate"
    elif total_entered.minor > fees.FORMAL_ENTRY_OVER.minor:
        fee_total = fees.mpf(total_entered, s.entry_date) + fees.hmf(total_entered, ocean=True)
        fee_basis = "MPF and HMF on the entered value"
    else:
        fee_total, fee_basis = Money.zero(USD), "informal entry: no MPF modelled"
    fees_by = allocate(fee_total, {k: v.minor for k, v in entered.items()}) if fee_total.minor else {}
    out = {}
    for ln in sorted(s.lines, key=lambda x: x.sku):
        if ln.sku not in goods:
            continue                    # not received, or not matched yet: it only took its share
        if ln.received <= 0 or ln.damaged < 0 or ln.damaged > ln.received:
            raise ledger.Invalid(f"{s.ref} {ln.sku}: {ln.received} received, {ln.damaged} damaged")
        g, gb = goods[ln.sku]
        f = freight_by.get(ln.sku, Money.zero(USD))
        fee = fees_by.get(ln.sku, Money.zero(USD))
        whole = g + f + duty[ln.sku] + fee
        parts = allocate(whole, {"accepted": ln.accepted, "quarantine": ln.damaged})
        out[ln.sku] = Landed(ln.sku, ln.received, ln.damaged, g, f, duty[ln.sku], fee,
                             parts.get("accepted", Money.zero(USD)).minor,
                             parts.get("quarantine", Money.zero(USD)).minor, ln.volume, entered[ln.sku],
                             {"goods": gb, "freight": f"{freight_basis} {freight.as_decimal()}, by volume",
                              "duty": duty_basis[ln.sku], "fees": f"{fee_basis}, by entered value"})
    return out
