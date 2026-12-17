"""Estimate the duty on an entry, line by line.

Why per line: each HTS number has its own rate, and the additional duties (Section 301 and the
like) apply to some numbers and not others. A container of side tables, lamps and throws is
three different calculations. Averaging over the box gets every one of them wrong.

Each line's value is converted to dollars on its own and rounded to the whole dollar (the 7501
reports entered value in whole dollars), each rate on each line is rounded to the cent on its own
(as the 7501 shows it), and the entry total is the sum of what is shown. MPF and
HMF are on the entered value of the whole entry.

The estimate is made at departure for the expected entry date (the ETA). The broker's 7501 is
the actual. When a rate changes between those days, the estimate is wrong for a reason nobody
did anything about, so the estimate says which days in its window have a change.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from truemargin.duty import fees
from truemargin.duty.rates import Applied, NoRate, NotAdValorem, RateBook, normalize_htsno
from truemargin.money import Money

USD = "USD"


@dataclass(frozen=True)
class EntryLine:
    line_no: int
    htsno: str
    description: str
    country: str                     # country of origin, ISO 2
    value: Money                     # invoice value of the line, any currency
    sku: str | None = None
    po_number: str | None = None


@dataclass(frozen=True)
class LineDuty:
    line_no: int
    htsno: str
    description: str
    entered_value: Money             # USD
    applied: tuple[tuple[Applied, Money], ...]   # each rate and its duty
    sku: str | None = None
    po_number: str | None = None

    @property
    def duty(self) -> Money:
        return sum((d for _, d in self.applied), Money.zero(USD))

    def as_dict(self) -> dict:
        return {"lineNo": self.line_no, "htsno": self.htsno, "description": self.description, "sku": self.sku,
                "poNumber": self.po_number, "enteredValue": str(self.entered_value.as_decimal()),
                "duty": str(self.duty.as_decimal()),
                "rates": [{"number": a.number, "label": a.label, "rate": a.rate, "duty": str(d.as_decimal())}
                          for a, d in self.applied]}


@dataclass(frozen=True)
class Problem:
    line_no: int | None
    code: str
    message: str

    def as_dict(self) -> dict:
        return {"lineNo": self.line_no, "code": self.code, "message": self.message}


@dataclass
class DutyEstimate:
    entry_date: date
    lines: list[LineDuty] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    rate_changes: list[dict] = field(default_factory=list)
    fx: dict[str, str] = field(default_factory=dict)
    ocean: bool = True

    @property
    def entered_value(self) -> Money:
        return sum((ln.entered_value for ln in self.lines), Money.zero(USD))

    @property
    def duty(self) -> Money:
        return sum((ln.duty for ln in self.lines), Money.zero(USD))

    @property
    def mpf(self) -> Money:
        return fees.mpf(self.entered_value, self.entry_date) if self.lines else Money.zero(USD)

    @property
    def hmf(self) -> Money:
        return fees.hmf(self.entered_value, ocean=self.ocean) if self.lines else Money.zero(USD)

    @property
    def total(self) -> Money:
        return self.duty + self.mpf + self.hmf

    @property
    def complete(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        return {"entryDate": self.entry_date.isoformat(), "enteredValue": str(self.entered_value.as_decimal()),
                "duty": str(self.duty.as_decimal()), "mpf": str(self.mpf.as_decimal()),
                "hmf": str(self.hmf.as_decimal()), "total": str(self.total.as_decimal()),
                "complete": self.complete, "fx": self.fx, "lines": [ln.as_dict() for ln in self.lines],
                "problems": [p.as_dict() for p in self.problems], "rateChanges": self.rate_changes}


def to_usd(value: Money, rates: dict[str, Decimal]) -> Money:
    """Entered value in whole dollars. Foreign units per dollar (as CBP's certified rates and the
    ECB cross rates are quoted)."""
    if value.currency == USD:
        amount = value.as_decimal()
    else:
        rate = rates.get(value.currency)
        if not rate:
            raise LookupError(f"no {value.currency} rate")
        amount = value.as_decimal() / rate
    return Money.of(amount.quantize(Decimal(1), ROUND_HALF_UP), USD)


def duty_on(value: Money, percent: Decimal) -> Money:
    return fees.percent_of(value, percent)


def estimate(lines: list[EntryLine], *, book: RateBook, entry_date: date, fx: dict[str, Decimal] | None = None,
             since: date | None = None, ocean: bool = True) -> DutyEstimate:
    """Duty, MPF and HMF for an entry on `entry_date`. Lines that can't be computed are listed as
    problems, never guessed. `since` (the departure day) lists rate changes between then and entry."""
    fx = fx or {}
    out = DutyEstimate(entry_date=entry_date, ocean=ocean, fx={k: str(v) for k, v in fx.items()})
    for ln in lines:
        try:
            htsno = normalize_htsno(ln.htsno)
        except ValueError as e:
            out.problems.append(Problem(ln.line_no, "not_classified", f"line {ln.line_no} ({ln.description}): {e}"))
            continue
        try:
            usd = to_usd(ln.value, fx)
        except LookupError as e:
            out.problems.append(Problem(ln.line_no, "no_fx_rate", f"line {ln.line_no}: {e}"))
            continue
        try:
            applied = book.applied(htsno, ln.country, entry_date)
        except NoRate as e:
            out.problems.append(Problem(ln.line_no, "no_rate", str(e)))
            continue
        except NotAdValorem as e:
            out.problems.append(Problem(ln.line_no, "not_ad_valorem", f"{htsno}: {e}"))
            continue
        out.lines.append(LineDuty(ln.line_no, htsno, ln.description, usd,
                                  tuple((a, duty_on(usd, a.percent)) for a in applied), ln.sku, ln.po_number))
        if since:
            for d in book.changes_between(htsno, ln.country, since, entry_date):
                out.rate_changes.append({"lineNo": ln.line_no, "htsno": htsno, "on": d.isoformat()})
    if out.lines and out.entered_value <= fees.FORMAL_ENTRY_OVER:
        out.problems.append(Problem(None, "informal_entry",
                                    f"entered value {out.entered_value} is not over $2,500: an informal entry, "
                                    "whose flat MPF is not modelled"))
    return out
