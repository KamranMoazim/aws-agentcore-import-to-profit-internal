"""Money as integer minor units with an ISO 4217 code.

Floats never touch an amount. A price of 48.50 USD is Money(4850, "USD").
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

# Minor-unit exponent per currency (ISO 4217). Only the currencies this business uses,
# plus a zero-decimal one so the code is never written as if every currency had cents.
EXPONENT = {"USD": 2, "CNY": 2, "EUR": 2, "GBP": 2, "JPY": 0}

_CODE = re.compile(r"^[A-Z]{3}$")


class CurrencyMismatch(ValueError):
    pass


@dataclass(frozen=True, order=True)
class Money:
    minor: int
    currency: str

    def __post_init__(self):
        if not isinstance(self.minor, int) or isinstance(self.minor, bool):
            raise TypeError("money is an integer number of minor units")
        if not _CODE.match(self.currency) or self.currency not in EXPONENT:
            raise ValueError(f"unsupported currency {self.currency!r}")

    @classmethod
    def of(cls, amount: str | int | Decimal, currency: str) -> "Money":
        """Money.of("48.50", "USD") -> Money(4850, "USD"). Refuses sub-minor precision."""
        if isinstance(amount, float):
            raise TypeError("pass amounts as str or Decimal, never float")
        exp = EXPONENT[currency]
        scaled = Decimal(amount) * (Decimal(10) ** exp)
        if scaled != scaled.to_integral_value():
            raise ValueError(f"{amount} has more than {exp} decimals for {currency}")
        return cls(int(scaled), currency)

    @classmethod
    def zero(cls, currency: str) -> "Money":
        return cls(0, currency)

    def _same(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise CurrencyMismatch(f"{self.currency} vs {other.currency}")

    def __add__(self, other: "Money") -> "Money":
        self._same(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._same(other)
        return Money(self.minor - other.minor, self.currency)

    def times(self, qty: int) -> "Money":
        if not isinstance(qty, int):
            raise TypeError("quantities are integers")
        return Money(self.minor * qty, self.currency)

    def split(self, weights: list[int]) -> list["Money"]:
        """Split into parts proportional to weights; parts always add back to the whole.

        Largest remainder: every part gets its floor, then the leftover minor units go to the
        parts with the biggest fractional remainders (ties to the earlier part).
        """
        if not weights or any(w < 0 for w in weights) or sum(weights) == 0:
            raise ValueError("weights must be non-negative and not all zero")
        total_w = sum(weights)
        sign = -1 if self.minor < 0 else 1
        whole = abs(self.minor)
        floors = [whole * w // total_w for w in weights]
        remainders = [whole * w % total_w for w in weights]
        left = whole - sum(floors)
        order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
        for i in order[:left]:
            floors[i] += 1
        return [Money(sign * f, self.currency) for f in floors]

    def percent_bp(self, basis_points: int) -> "Money":
        """Basis points of this amount, rounded half-even to a minor unit (3000 bp = 30%)."""
        q = (Decimal(self.minor) * basis_points / Decimal(10000)).quantize(Decimal(1), ROUND_HALF_EVEN)
        return Money(int(q), self.currency)

    def as_decimal(self) -> Decimal:
        return Decimal(self.minor).scaleb(-EXPONENT[self.currency])

    def __str__(self) -> str:
        exp = EXPONENT[self.currency]
        return f"{self.as_decimal():,.{exp}f} {self.currency}"
