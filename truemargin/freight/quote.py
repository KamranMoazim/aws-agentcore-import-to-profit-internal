"""The forwarder's quote, and the freight estimate it gives a shipment.

A quote (a rate confirmation) prices one lane and equipment for sailings in a window: ocean
freight and surcharges per container, documents and the ISF per bill of lading, the broker's fee
per entry, the chassis per day. It's the best number there is before the bill, so it's what the
shipment is estimated, and later accrued, at.

A day-priced line (the chassis) needs a number of days, which the quote assumes and the bill
will count. A quote outside its validity window still estimates, but says so: a sailing booked
on an expired quote is priced at whatever the forwarder bills.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from truemargin.freight.charges import BASES, BY_CODE
from truemargin.money import Money

USD = "USD"


@dataclass(frozen=True)
class QuoteLine:
    code: str
    amount: Money              # per unit of the basis
    basis: str                 # container | bl | entry | day | shipment
    days: int = 0              # for a day-priced line: the days the quote assumes, per container

    def __post_init__(self):
        if self.code not in BY_CODE:
            raise ValueError(f"unknown charge {self.code!r}")
        if self.basis not in BASES or self.basis == "percent":
            raise ValueError(f"{self.code}: basis {self.basis!r} can't be estimated per unit")
        if self.basis == "day" and self.days <= 0:
            raise ValueError(f"{self.code}: a charge per day needs the days the quote assumes")
        if self.amount.currency != USD:
            raise ValueError(f"{self.code}: quotes are in USD here, got {self.amount.currency}")


@dataclass(frozen=True)
class Quote:
    ref: str
    forwarder: str
    lane: str                  # "CNYTN-USNWK"
    container_type: str        # 40HC
    valid_from: date
    valid_to: date
    lines: tuple[QuoteLine, ...]

    def valid_on(self, on: date) -> bool:
        return self.valid_from <= on <= self.valid_to


@dataclass(frozen=True)
class EstimateLine:
    code: str
    quantity: Decimal
    unit: Money
    amount: Money

    def as_dict(self) -> dict:
        return {"code": self.code, "quantity": str(self.quantity), "unit": str(self.unit.as_decimal()),
                "amount": str(self.amount.as_decimal())}


@dataclass
class FreightEstimate:
    quote_ref: str
    lines: list[EstimateLine] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def total(self) -> Money:
        return sum((ln.amount for ln in self.lines), Money.zero(USD))


def estimate(quote: Quote, *, containers: int, container_type: str, bills: int = 1, entries: int = 1,
             sailing: date) -> FreightEstimate:
    """The quote applied to one shipment's counts. Nothing is dropped: a quote for other
    equipment or outside its window still prices, with a note a person reads."""
    if containers < 1 or bills < 1 or entries < 0:
        raise ValueError("a shipment has at least one container and one bill of lading")
    out = FreightEstimate(quote.ref)
    if container_type != quote.container_type:
        out.notes.append(f"quote {quote.ref} prices {quote.container_type}, the booking is {container_type}")
    if not quote.valid_on(sailing):
        out.notes.append(f"quote {quote.ref} is valid {quote.valid_from} to {quote.valid_to}, "
                         f"the sailing is {sailing}")
    per = {"container": containers, "bl": bills, "entry": entries, "shipment": 1}
    for ln in quote.lines:
        qty = Decimal(ln.days * containers) if ln.basis == "day" else Decimal(per[ln.basis])
        if qty == 0:
            continue
        out.lines.append(EstimateLine(ln.code, qty, ln.amount, Money(int(ln.amount.minor * qty), USD)))
    return out
