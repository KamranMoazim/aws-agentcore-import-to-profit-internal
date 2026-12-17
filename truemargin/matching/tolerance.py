"""The limits inside which the system may accept a variance on its own.

These are the "Decision rights" numbers in PLAN.md, in one place, as data:

| Variance             | Accepted alone when                                                   | Otherwise |
| -------------------- | --------------------------------------------------------------------- | --------- |
| Quantity on receipt  | under 2% of the line AND under 200 USD, and the supplier has fewer    | AP clerk  |
|                      | than 3 quantity variances in the 90 days before this one              |           |
| Unit price vs PO     | under 1% AND under 50 USD a line                                      | AP clerk  |

"Under" is strict: exactly 2% or exactly 200.00 USD goes to a person. The percentage is
decided on the exact fraction (difference x 10000 < limit x basis), never on a rounded
percentage, so 1.996% is not rounded up into a breach and 2.004% is not rounded down out of
one. Dollar limits apply to every currency through the USD amount, rounded to the cent the
way the ledger would book it.

Day 23 writes the same numbers into Cedar for the agents. These are the ones the match engine
uses; a test checks they still say what PLAN.md says.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from truemargin.money import Money


@dataclass(frozen=True)
class QuantityRule:
    max_bp: int = 200                 # strictly under 2% of the line
    max_usd_minor: int = 20_000       # strictly under 200.00 USD
    max_recent: int = 3               # the supplier has fewer than 3 such variances ...
    window_days: int = 90             # ... in the 90 days before this one


@dataclass(frozen=True)
class PriceRule:
    max_bp: int = 100                 # strictly under 1% of the line at the PO price
    max_usd_minor: int = 5_000        # strictly under 50.00 USD a line


@dataclass(frozen=True)
class Tolerances:
    version: str = "decision-rights-v1"
    quantity: QuantityRule = QuantityRule()
    price: PriceRule = PriceRule()

    def as_json(self) -> dict:
        return {"version": self.version, "quantity": asdict(self.quantity), "price": asdict(self.price)}


TOLERANCES = Tolerances()


@dataclass(frozen=True)
class Verdict:
    within: bool
    rule: str          # the rule applied, in words
    reason: str        # why this variance is inside or outside it


def under_percent(diff: int, basis: int, max_bp: int) -> bool:
    """diff / basis < max_bp / 10000, exactly, in integers."""
    if diff < 0 or basis < 0:
        raise ValueError("difference and basis are magnitudes")
    if basis == 0:
        return diff == 0
    return diff * 10_000 < max_bp * basis


def bp_text(bp: int) -> str:
    return f"{bp // 100}.{bp % 100:02d}%"


def usd_text(minor: int) -> str:
    return str(Money(minor, "USD"))


def judge_quantity(diff: int, basis: int, usd: Money | None, recent: int, rule: QuantityRule) -> Verdict:
    """A quantity variance of `diff` units on a line of `basis` units worth `usd`."""
    words = (f"quantity: under {bp_text(rule.max_bp)} of the line and under {usd_text(rule.max_usd_minor)}, "
             f"fewer than {rule.max_recent} quantity variances from this supplier in {rule.window_days} days")
    if usd is None:
        return Verdict(False, words, "no USD rate for this currency, so the dollar limit cannot be checked")
    if usd.currency != "USD":
        raise ValueError("the dollar limit is checked on a USD amount")
    if not under_percent(diff, basis, rule.max_bp):
        return Verdict(False, words, f"{diff} of {basis} units is not under {bp_text(rule.max_bp)}")
    if usd.minor >= rule.max_usd_minor:
        return Verdict(False, words, f"{usd} is not under {usd_text(rule.max_usd_minor)}")
    if recent >= rule.max_recent:
        return Verdict(False, words, f"the supplier already has {recent} quantity variances in "
                                     f"{rule.window_days} days")
    return Verdict(True, words, f"{diff} of {basis} units, {usd}, {recent} earlier in {rule.window_days} days: "
                                f"accepted without a person")


def judge_price(diff_minor: int, basis_minor: int, usd: Money | None, rule: PriceRule) -> Verdict:
    """A price variance of `diff_minor` on a line worth `basis_minor` at the PO price."""
    words = f"price: under {bp_text(rule.max_bp)} and under {usd_text(rule.max_usd_minor)} a line"
    if usd is None:
        return Verdict(False, words, "no USD rate for this currency, so the dollar limit cannot be checked")
    if usd.currency != "USD":
        raise ValueError("the dollar limit is checked on a USD amount")
    if not under_percent(diff_minor, basis_minor, rule.max_bp):
        return Verdict(False, words, f"the line differs from the PO price by {bp_text(_bp(diff_minor, basis_minor))} "
                                     f"or more, not under {bp_text(rule.max_bp)}")
    if usd.minor >= rule.max_usd_minor:
        return Verdict(False, words, f"{usd} is not under {usd_text(rule.max_usd_minor)}")
    return Verdict(True, words, f"{usd} on the line: rounding or a small FX difference, accepted without a person")


def _bp(part: int, whole: int) -> int:
    """Floor of part/whole in basis points, for messages only."""
    return 0 if whole <= 0 else part * 10_000 // whole
