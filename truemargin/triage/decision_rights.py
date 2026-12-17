"""Day 23: which exceptions the system may settle without asking, in Python.

PLAN.md's decision rights table, split by who can check each limit:

| Exception                 | Decided alone when                                   | Checked by          |
| ------------------------- | ---------------------------------------------------- | ------------------- |
| Quantity short or over    | under 2% of the line and under 200.00 USD            | Cedar, then the tool |
|                           | and the supplier has fewer than 3 in 90 days         | the tool (a count)   |
| Unit price vs PO          | under 1% and under 50.00 USD a line                  | Cedar, then the tool |
| Freight bill vs accrual   | under 5% and under 300.00 USD                        | Cedar, then the tool |
| Duty, SKU match, bank     | never                                                | Cedar forbids        |
| Every agent, every day    | the total settled alone stays under 1,000.00 USD     | the tool (a sum)     |

Cedar on the Gateway sees one call: the numbers the agent sent. It can say "1.82% is not under
1%", but it can't count the supplier's earlier variances or add up what every agent settled
today, and it can't know whether the numbers the agent sent are true. So the tool re-reads them
from the database, applies the same per-call limits, and adds the two rules that need history.

`policies/decision_rights.cedar` must say what `per_call` says; a test runs both over a grid.
The quantity and price numbers are day 12's (`truemargin.matching.tolerance`), so the matcher,
the policy and the tool can't drift apart.
"""
from __future__ import annotations

from dataclasses import dataclass

from truemargin.matching.tolerance import TOLERANCES


@dataclass(frozen=True)
class Limit:
    max_bp: int                 # strictly under this many basis points
    max_usd_minor: int          # and strictly under this many US cents
    policy_id: str              # the Cedar policy that permits it
    max_recent: int | None = None     # fewer than this many earlier variances from the supplier ...
    window_days: int | None = None    # ... in this many days before this one


_Q, _P = TOLERANCES.quantity, TOLERANCES.price
LIMITS: dict[str, Limit] = {
    "match.quantity_short": Limit(_Q.max_bp, _Q.max_usd_minor, "resolve_quantity_within_tolerance",
                                  _Q.max_recent, _Q.window_days),
    "match.quantity_over": Limit(_Q.max_bp, _Q.max_usd_minor, "resolve_quantity_within_tolerance",
                                 _Q.max_recent, _Q.window_days),
    "match.price": Limit(_P.max_bp, _P.max_usd_minor, "resolve_price_within_tolerance"),
    "freight_vs_accrual": Limit(500, 30_000, "resolve_freight_within_tolerance"),
}

# Never settled alone, whatever the amount. The reason is what the refusal says.
NEVER_ALONE: dict[str, str] = {
    "duty_vs_estimate": "duty errors are a compliance matter: the controller decides",
    "sku_match_needed": "a SKU mapping is confirmed by a person the first time",
    "vendor_bank_change": "bank details are never changed by the system, only after a call-back",
    "rejected_as_fraud": "fraud is reported by a person",
}

FLEET_CAP_USD_MINOR = 100_000      # all agents together, per New York calendar day, strictly under
SYSTEM_ACTOR = "system:decision-rights"


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str
    policy_id: str = ""


def per_call(exception_type: str, variance_bp: int, amount_usd_minor: int) -> Verdict:
    """What the Cedar policy decides for one call, from the numbers in the call alone."""
    if exception_type in NEVER_ALONE:
        return Verdict(False, NEVER_ALONE[exception_type])
    limit = LIMITS.get(exception_type)
    if limit is None:
        return Verdict(False, f"{exception_type} is not in the decision rights: a person decides")
    if variance_bp < 0 or amount_usd_minor < 0:
        return Verdict(False, "a variance is a magnitude, never negative")
    if variance_bp >= limit.max_bp:
        return Verdict(False, f"{_pct(variance_bp)} is not under {_pct(limit.max_bp)}")
    if amount_usd_minor >= limit.max_usd_minor:
        return Verdict(False, f"{_usd(amount_usd_minor)} is not under {_usd(limit.max_usd_minor)}")
    return Verdict(True, f"{_pct(variance_bp)} and {_usd(amount_usd_minor)}: inside the limits for "
                         f"{exception_type}", limit.policy_id)


def with_history(exception_type: str, recent: int, settled_today_usd_minor: int, amount_usd_minor: int) -> Verdict:
    """The two rules Cedar can't check: the supplier's recent count and the fleet's daily total."""
    limit = LIMITS[exception_type]
    if limit.max_recent is not None and recent >= limit.max_recent:
        return Verdict(False, f"the supplier already has {recent} such variances in {limit.window_days} days")
    if settled_today_usd_minor + amount_usd_minor >= FLEET_CAP_USD_MINOR:
        return Verdict(False, f"{_usd(settled_today_usd_minor)} was already settled without a person today; "
                              f"another {_usd(amount_usd_minor)} would reach the {_usd(FLEET_CAP_USD_MINOR)} cap")
    return Verdict(True, "inside the supplier and fleet limits")


def ceil_bp(diff_minor: int, basis_minor: int) -> int:
    """diff/basis in basis points, rounded up, so a limit is never passed by rounding."""
    if basis_minor <= 0:
        raise ValueError("the basis must be positive")
    return -(-abs(diff_minor) * 10_000 // basis_minor)


def _pct(bp: int) -> str:
    return f"{bp // 100}.{bp % 100:02d}%"


def _usd(minor: int) -> str:
    return f"{minor // 100:,}.{minor % 100:02d} USD"
