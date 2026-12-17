"""HTS rates and tariff actions, each in force between two dates.

Duty is assessed at the rate in force on the date of entry (19 CFR 141.69), not the day the
goods were bought or loaded. So every rate here carries `effective_from` and `effective_to`, and
a lookup always asks "on which day?".

Two kinds of rate:

* **The HTS line itself** (`HtsRate`): column 1 General for a 10-digit statistical number, such
  as 9403.60.8081 "Free". It changes when the HTS is revised.
* **Tariff actions** (`TariffAction`): additional duties in chapter 99 that stack on top for some
  countries of origin, such as Section 301 on goods of China (9903.88.03, 25% for list 3). Each
  covers a set of HTS prefixes and has its own start and end dates.

Only ad valorem rates ("Free", "25%", "3.9%") are computed. A specific or compound rate
("2.8¢/kg + 5%") needs a quantity in the HTS unit, which this importer's lines don't carry, so
the line is flagged for a person instead of guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

HTS10 = re.compile(r"^\d{4}\.\d{2}\.\d{4}$")
_PCT = re.compile(r"^(\d+(?:\.\d+)?)\s*%$")


class NoRate(LookupError):
    """No rate is in force for this HTS number on that day: a person classifies or updates the table."""


class NotAdValorem(ValueError):
    """A specific or compound rate: needs a quantity basis, so a person computes it."""


def normalize_htsno(raw: str) -> str:
    """'9403608081', '9403.60.80.81' and '9403.60.8081' are the same statistical number."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) != 10:
        raise ValueError(f"{raw!r} is not a 10-digit HTS number")
    return f"{digits[:4]}.{digits[4:6]}.{digits[6:]}"


def ad_valorem(text: str) -> Decimal:
    """'Free' -> 0, '25%' -> 25, '3.9%' -> 3.9 (percent). Anything else is not ad valorem."""
    t = (text or "").strip()
    if t.lower() == "free":
        return Decimal(0)
    m = _PCT.match(t)
    if not m:
        raise NotAdValorem(f"rate {text!r} is not ad valorem")
    return Decimal(m.group(1))


@dataclass(frozen=True)
class HtsRate:
    htsno: str
    general: str                     # column 1 General, as the HTS prints it
    effective_from: date
    effective_to: date | None = None
    description: str = ""
    source: str = "usitc"

    def __post_init__(self):
        if not HTS10.match(self.htsno):
            raise ValueError(f"{self.htsno!r} is not a 10-digit HTS number")
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError(f"{self.htsno}: ends before it starts")

    def in_force(self, on: date) -> bool:
        return self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)


@dataclass(frozen=True)
class TariffAction:
    heading: str                     # chapter 99 number reported on the 7501, e.g. 9903.88.03
    name: str                        # "Section 301, list 3"
    rate: str                        # "25%"
    countries: tuple[str, ...]       # ISO country of origin it applies to
    covers: tuple[str, ...]          # HTS prefixes, any length ("9403.60.80", "6301.90")
    effective_from: date
    effective_to: date | None = None
    excludes: tuple[str, ...] = ()   # exclusions granted for specific numbers

    def applies(self, htsno: str, country: str, on: date) -> bool:
        return (country in self.countries
                and self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)
                and any(htsno.startswith(p) for p in self.covers)
                and not any(htsno.startswith(p) for p in self.excludes))


@dataclass(frozen=True)
class Applied:
    """One rate that applies to a line: the HTS line itself or a tariff action."""
    number: str                      # HTS or chapter 99 number
    label: str
    rate: str
    percent: Decimal


@dataclass
class RateBook:
    rates: list[HtsRate] = field(default_factory=list)
    actions: list[TariffAction] = field(default_factory=list)

    def general(self, htsno: str, on: date) -> HtsRate:
        found = [r for r in self.rates if r.htsno == htsno and r.in_force(on)]
        if not found:
            raise NoRate(f"no rate for {htsno} in force on {on}")
        if len(found) > 1:
            raise NoRate(f"{len(found)} rates for {htsno} overlap on {on}")
        return found[0]

    def applied(self, htsno: str, country: str, on: date) -> list[Applied]:
        """The HTS rate, then each additional duty, for goods of `country` entered `on`."""
        htsno = normalize_htsno(htsno)
        base = self.general(htsno, on)
        out = [Applied(htsno, base.description or "HTS general rate", base.general, ad_valorem(base.general))]
        for a in self.actions:
            if a.applies(htsno, country, on):
                out.append(Applied(a.heading, a.name, a.rate, ad_valorem(a.rate)))
        return out

    def changes_between(self, htsno: str, country: str, start: date, end: date) -> list[date]:
        """Days in (start, end] on which what applies to this line changes."""
        days = set()
        for r in self.rates:
            if r.htsno == htsno:
                days.update(d for d in (r.effective_from,) if start < d <= end)
                if r.effective_to:
                    days.update(d for d in (date.fromordinal(r.effective_to.toordinal() + 1),) if start < d <= end)
        for a in self.actions:
            if country in a.countries and any(htsno.startswith(p) for p in a.covers):
                days.update(d for d in (a.effective_from,) if start < d <= end)
                if a.effective_to:
                    days.update(d for d in (date.fromordinal(a.effective_to.toordinal() + 1),) if start < d <= end)
        return sorted(days)
