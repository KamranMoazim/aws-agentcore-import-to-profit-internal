"""Merchandise Processing Fee and Harbor Maintenance Fee on a formal entry.

MPF is 0.3464% of the entered value of the whole entry, held between a floor and a cap that CBP
adjusts every fiscal year (October 1). HMF is 0.125% of the value of goods unloaded at a US
seaport, with no floor or cap. Both are paid with the duty on the 7501 (class codes 499 and 501).

Values below are from CBP's annual user fee notices: FY2026 (from 2025-10-01) and FY2027 (from
2026-10-01, Federal Register 2026-15530). A year that isn't in the table is refused rather than
guessed, so the table has to be updated before October 1.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from truemargin.money import Money

MPF_CLASS = "499"
HMF_CLASS = "501"
HMF_PERCENT = Decimal("0.125")
FORMAL_ENTRY_OVER = Money.of("2500", "USD")     # at or below: an informal entry, flat MPF (not modelled)


@dataclass(frozen=True)
class MpfYear:
    fiscal_year: int
    starts: date
    percent: Decimal
    minimum: Money
    maximum: Money


MPF_TABLE = (
    MpfYear(2026, date(2025, 10, 1), Decimal("0.3464"), Money.of("33.58", "USD"), Money.of("651.50", "USD")),
    MpfYear(2027, date(2026, 10, 1), Decimal("0.3464"), Money.of("34.58", "USD"), Money.of("670.86", "USD")),
)


class UnknownFeeYear(LookupError):
    pass


def fiscal_year(on: date) -> int:
    return on.year + 1 if on.month >= 10 else on.year


def mpf_year(on: date) -> MpfYear:
    fy = fiscal_year(on)
    for y in MPF_TABLE:
        if y.fiscal_year == fy:
            return y
    raise UnknownFeeYear(f"no MPF floor and cap for fiscal year {fy}: update truemargin/duty/fees.py")


def percent_of(value: Money, percent: Decimal) -> Money:
    """Percent of a dollar amount, rounded half up to the cent."""
    cents = (Decimal(value.minor) * percent / 100).quantize(Decimal(1), ROUND_HALF_UP)
    return Money(int(cents), value.currency)


def mpf(entered_value: Money, entry_date: date) -> Money:
    y = mpf_year(entry_date)
    raw = percent_of(entered_value, y.percent)
    return max(y.minimum, min(raw, y.maximum))


def hmf(entered_value: Money, *, ocean: bool = True) -> Money:
    return percent_of(entered_value, HMF_PERCENT) if ocean else Money.zero(entered_value.currency)
