"""Day 23: the decision rights in Python: the per-call limits Cedar also checks, and the two that
need history (the supplier's recent count and the fleet's daily cap), which only the tool can check."""
import pytest

from truemargin.triage import decision_rights as dr


@pytest.mark.parametrize("kind,bp,usd,allowed", [
    ("match.quantity_short", 199, 19_999, True),
    ("match.quantity_short", 200, 100, False),
    ("match.quantity_over", 50, 20_000, False),
    ("match.price", 99, 4_999, True),
    ("match.price", 100, 10, False),
    ("match.price", 10, 5_000, False),
    ("freight_vs_accrual", 499, 29_999, True),
    ("freight_vs_accrual", 730, 23_200, False),
    ("duty_vs_estimate", 0, 0, False),
    ("vendor_bank_change", 0, 0, False),
    ("receiving_damaged", 0, 0, False),
])
def test_per_call(kind, bp, usd, allowed):
    assert dr.per_call(kind, bp, usd).allowed is allowed


def test_refusals_say_why_in_words():
    assert dr.per_call("freight_vs_accrual", 730, 23_200).reason == "7.30% is not under 5.00%"
    assert dr.per_call("match.price", 10, 5_000).reason == "50.00 USD is not under 50.00 USD"
    assert "compliance" in dr.per_call("duty_vs_estimate", 1, 1).reason
    assert "a person decides" in dr.per_call("stock_difference", 1, 1).reason
    ok = dr.per_call("freight_vs_accrual", 300, 9_540)
    assert (ok.policy_id, ok.reason) == ("resolve_freight_within_tolerance",
                                         "3.00% and 95.40 USD: inside the limits for freight_vs_accrual")


def test_the_supplier_count_applies_to_quantities_only():
    assert dr.with_history("match.quantity_short", 2, 0, 100).allowed
    v = dr.with_history("match.quantity_short", 3, 0, 100)
    assert not v.allowed and "3 such variances in 90 days" in v.reason
    assert dr.with_history("match.price", 9, 0, 100).allowed
    assert dr.with_history("freight_vs_accrual", 9, 0, 100).allowed


def test_the_fleet_cap_is_strictly_under_1000_usd_a_day():
    assert dr.with_history("freight_vs_accrual", 0, 90_459, 9_540).allowed           # 999.99
    v = dr.with_history("freight_vs_accrual", 0, 90_460, 9_540)                      # exactly 1,000.00
    assert not v.allowed and "904.60 USD was already settled" in v.reason and "1,000.00 USD cap" in v.reason


def test_basis_points_round_up_so_rounding_never_passes_a_limit():
    assert dr.ceil_bp(23_200, 318_000) == 730          # 7.2955% -> 7.30%
    assert dr.ceil_bp(-9_540, 318_000) == 300
    assert dr.ceil_bp(1, 10_001) == 1                  # 0.0099% is not 0
    with pytest.raises(ValueError):
        dr.ceil_bp(1, 0)
