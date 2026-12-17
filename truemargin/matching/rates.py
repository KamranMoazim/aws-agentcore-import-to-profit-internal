"""USD amounts for the dollar limits.

STUB for day 18. Day 18 records daily ECB reference rates (Frankfurter) in `master.fx_rate`
and the bank's rate on payment day. Until then the match engine converts with a fixed rate,
7.1250 CNY per USD, the illustrative rate the day 16 ledger examples use. Anything that
needs a real rate (a booking, a payment) must not use this provider.

A rate is quoted the way ECB and the bank quote it: foreign units per 1 USD.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Mapping, Protocol

from truemargin import ledger
from truemargin.money import Money


class RateProvider(Protocol):
    def foreign_per_usd(self, currency: str, on: date) -> Decimal | None: ...

    def describe(self) -> dict: ...


@dataclass(frozen=True)
class FixedRates:
    rates: Mapping[str, Decimal] = field(default_factory=dict)
    source: str = "stub"

    def foreign_per_usd(self, currency: str, on: date) -> Decimal | None:
        if currency == "USD":
            return Decimal(1)
        return self.rates.get(currency)

    def describe(self) -> dict:
        return {"source": self.source, "foreignPerUsd": {k: str(v) for k, v in sorted(self.rates.items())}}


STUB_RATES = FixedRates({"CNY": Decimal("7.1250")},
                        "stub until day 18: fixed 7.1250 CNY per USD, for tolerance checks only")


def to_usd(amount: Money, on: date, rates: RateProvider) -> Money | None:
    """The USD amount, rounded half-even to the cent, or None when there is no rate."""
    if amount.currency == "USD":
        return amount
    rate = rates.foreign_per_usd(amount.currency, on)
    if rate is None:
        return None
    return ledger.to_functional(amount, rate)
