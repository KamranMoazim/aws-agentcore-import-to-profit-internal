"""Day 12: the tolerances and the match engine, pure Python."""
import re
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from truemargin.matching import engine, tolerance
from truemargin.matching.engine import InvoiceLine, LineInputs, PoLine, Received, match_line
from truemargin.matching.rates import STUB_RATES, FixedRates, to_usd
from truemargin.matching.tolerance import TOLERANCES, judge_price, judge_quantity, under_percent
from truemargin.money import Money

ROOT = Path(__file__).resolve().parents[2]
RECEIVED_ON = date(2026, 11, 24)


def usd(s):
    return Money.of(s, "USD")


def cny(s):
    return Money.of(s, "CNY")


LAMP = PoLine("PO-1042", 2, "FSLY", "LY-LP-2210", "LAMP-CER-SAGE", 100, usd("22.00"))
OAK = PoLine("PO-1042", 1, "FSLY", "LY-ST-0458", "OAK-SIDE-NAT", 240, usd("48.50"))
T150 = PoLine("PO-1043", 2, "DGBW", "BW-TH-15020", "THROW-LIN-150", 200, cny("85.50"))


def inv(po: PoLine, qty: int, price: str | None = None, amount: str | None = None, doc=1, line=1,
        on=date(2026, 10, 18), cur=None) -> InvoiceLine:
    cur = cur or po.unit_price.currency
    p = Money.of(price, cur) if price else Money(po.unit_price.minor, cur)
    a = Money.of(amount, cur) if amount else p.times(qty)
    return InvoiceLine(doc, f"INV-{doc}", line, po.item_code, qty, p, a, on)


def got(n, damaged=0, on=RECEIVED_ON):
    return Received(n, damaged, (("task-1", 1),), on)


def run(po, invoices=(), received=None, closed=True, recent=(), rates=STUB_RATES):
    return match_line(LineInputs(po, tuple(invoices), received, closed, tuple(recent)), rates)


# ---- the tolerances are the plan's decision rights --------------------------------------------------------

def test_the_numbers_are_the_ones_in_the_plan():
    plan = (ROOT / "PLAN.md").read_text()
    row = re.search(r"\| Quantity variance on receipt \| Under (\d+)% of the line and under \$(\d+), and the supplier "
                    r"has fewer than (\d+) such variances in (\d+) days \|", plan)
    assert row, "the decision rights row for quantity moved; update tolerance.py with it"
    pct, dollars, count, days = map(int, row.groups())
    q = TOLERANCES.quantity
    assert (q.max_bp, q.max_usd_minor, q.max_recent, q.window_days) == (pct * 100, dollars * 100, count, days)
    row = re.search(r"\| Unit price variance vs PO \| Under (\d+)% and under \$(\d+) a line", plan)
    pct, dollars = map(int, row.groups())
    assert (TOLERANCES.price.max_bp, TOLERANCES.price.max_usd_minor) == (pct * 100, dollars * 100)


@given(diff=st.integers(0, 10**7), basis=st.integers(1, 10**7), max_bp=st.integers(1, 10_000))
def test_under_percent_is_the_exact_fraction(diff, basis, max_bp):
    assert under_percent(diff, basis, max_bp) == (Fraction(diff, basis) < Fraction(max_bp, 10_000))


def test_exactly_2_percent_is_not_under_2_percent():
    assert under_percent(2, 100, 200) is False
    assert under_percent(199, 10_000, 200) is True
    assert under_percent(200, 10_000, 200) is False
    # 1.996% would round to 2.00% for display; the decision is on the fraction, so it is under.
    assert under_percent(499, 25_000, 200) is True
    assert under_percent(0, 0, 200) is True and under_percent(1, 0, 200) is False


@settings(max_examples=300)
@given(diff=st.integers(0, 5000), basis=st.integers(1, 100_000), usd_minor=st.integers(0, 40_000),
       recent=st.integers(0, 6))
def test_quantity_verdict_is_all_three_limits(diff, basis, usd_minor, recent):
    v = judge_quantity(diff, basis, Money(usd_minor, "USD"), recent, TOLERANCES.quantity)
    assert v.within == (diff * 100 < 2 * basis and usd_minor < 20_000 and recent < 3)


@pytest.mark.parametrize("usd_amount, within", [("199.99", True), ("200.00", False), ("200.01", False)])
def test_exactly_200_dollars_is_not_under_200(usd_amount, within):
    assert judge_quantity(1, 1000, usd(usd_amount), 0, TOLERANCES.quantity).within is within


@settings(max_examples=300)
@given(diff=st.integers(0, 10**6), basis=st.integers(1, 10**8), usd_minor=st.integers(0, 10_000))
def test_price_verdict_is_both_limits(diff, basis, usd_minor):
    v = judge_price(diff, basis, Money(usd_minor, "USD"), TOLERANCES.price)
    assert v.within == (diff * 100 < basis and usd_minor < 5_000)


def test_without_a_usd_rate_nothing_is_accepted_alone():
    assert judge_quantity(1, 1000, None, 0, TOLERANCES.quantity).within is False
    assert judge_price(1, 1000, None, TOLERANCES.price).within is False
    with pytest.raises(ValueError):
        judge_quantity(1, 1000, cny("1.00"), 0, TOLERANCES.quantity)


# ---- dollar limits on yuan lines ----------------------------------------------------------------------------

def test_the_stub_rate_converts_to_the_cent():
    assert to_usd(cny("256.50"), RECEIVED_ON, STUB_RATES) == usd("36.00")
    assert to_usd(cny("1425.00"), RECEIVED_ON, STUB_RATES) == usd("200.00")
    assert to_usd(cny("1424.92"), RECEIVED_ON, STUB_RATES) == usd("199.99")
    assert to_usd(usd("5.00"), RECEIVED_ON, FixedRates()) == usd("5.00")
    assert to_usd(Money.of("5", "JPY"), RECEIVED_ON, STUB_RATES) is None
    assert STUB_RATES.describe()["foreignPerUsd"] == {"CNY": "7.1250"}


@settings(max_examples=200)
@given(minor=st.integers(0, 10**9))
def test_conversion_never_uses_floats_and_rounds_half_even(minor):
    got_usd = to_usd(Money(minor, "CNY"), RECEIVED_ON, STUB_RATES)
    exact = Decimal(minor) / Decimal("7.1250")
    assert abs(Decimal(got_usd.minor) - exact) <= Decimal("0.5")


def test_a_yuan_line_is_judged_on_its_usd_amount():
    # 1,000 throws ordered and billed, 16 over: 1.6%, 1,368.00 CNY = 192.00 USD. Under both limits.
    po = replace(T150, ordered=1000)
    r = run(po, [inv(po, 1000)], got(1016))
    (v,) = r.variances
    assert (v.amount, v.amount_usd, v.percent_bp, v.within_tolerance) == (cny("1368.00"), usd("192.00"), 160, True)


def test_a_yuan_line_over_200_dollars_goes_to_a_person_even_under_2_percent():
    po = replace(T150, ordered=2000)
    r = run(po, [inv(po, 2000)], got(2017))          # 17 x 85.50 = 1,453.50 CNY = 204.00 USD, 0.85%
    (v,) = r.variances
    assert (v.amount_usd, v.percent_bp, v.within_tolerance, r.status) == (usd("204.00"), 85, False, "over")


# ---- the running example -------------------------------------------------------------------------------------

def test_oak_tables_match_and_fob_damage_is_not_a_supplier_variance():
    r = run(OAK, [inv(OAK, 240)], got(240, damaged=3))
    assert (r.status, r.received, r.damaged, r.payable_quantity, r.payable, r.disputed) == (
        "matched", 240, 3, 240, usd("11640.00"), usd("0.00"))
    assert r.variances == () and "not a supplier variance" in r.notes[0]


def test_under_ddp_damaged_units_count_as_not_delivered():
    po = replace(OAK, incoterm="DDP")
    r = run(po, [inv(po, 240)], got(240, damaged=3))
    (v,) = r.variances
    assert (v.kind, v.quantity, v.amount, v.percent_bp, v.within_tolerance) == (
        "quantity_short", 3, usd("145.50"), 125, True)             # 1.25% and 145.50 USD: inside, recorded
    assert (r.status, r.payable_quantity, r.disputed) == ("matched", 237, usd("145.50"))


def test_lamps_95_of_100_are_short_5_percent_outside():
    r = run(LAMP, [inv(LAMP, 100)], got(95))
    (v,) = r.variances
    assert (r.status, v.kind, v.quantity, v.amount, v.amount_usd, v.percent_bp, v.within_tolerance) == (
        "short", "quantity_short", 5, usd("110.00"), usd("110.00"), 500, False)
    assert (r.payable_quantity, r.payable, r.disputed, r.invoiced_amount) == (
        95, usd("2090.00"), usd("110.00"), usd("2200.00"))
    assert v.key("PO-1042", r.line_key) == "PO-1042:2:quantity_short"
    assert v.occurred_on == RECEIVED_ON


def test_throws_203_of_200_are_over_inside_tolerance_and_the_extra_go_to_stock_free():
    r = run(T150, [inv(T150, 200, on=date(2026, 10, 24))], got(203, on=date(2026, 11, 25)))
    (v,) = r.variances
    assert (r.status, v.kind, v.quantity, v.amount, v.amount_usd, v.percent_bp, v.within_tolerance) == (
        "matched", "quantity_over", 3, cny("256.50"), usd("36.00"), 150, True)
    assert (r.payable_quantity, r.payable, r.disputed, r.accepted_unbilled) == (200, cny("17100.00"), cny("0.00"), 3)


# ---- the cases ---------------------------------------------------------------------------------------------

def test_matched_exactly():
    r = run(LAMP, [inv(LAMP, 100)], got(100))
    assert (r.status, r.variances, r.payable, r.disputed) == ("matched", (), usd("2200.00"), usd("0.00"))


def test_partial_before_close_is_not_short():
    r = run(LAMP, [inv(LAMP, 100)], got(60), closed=False)
    assert (r.status, r.variances, r.payable_quantity, r.payable, r.disputed) == (
        "partial", (), 60, usd("1320.00"), usd("880.00"))


def test_nothing_counted_yet_is_awaiting_receipt():
    r = run(LAMP, [inv(LAMP, 100)], None, closed=False)
    assert (r.status, r.received, r.payable) == ("awaiting_receipt", None, usd("0.00"))


def test_closed_with_nothing_counted_is_a_full_short():
    r = run(LAMP, [inv(LAMP, 100)], None, closed=True)
    (v,) = r.variances
    assert (r.status, v.quantity, v.percent_bp, v.amount) == ("short", 100, 10000, usd("2200.00"))


def test_received_not_billed_waits_for_the_invoice():
    r = run(LAMP, [], got(95))
    assert (r.status, r.variances, r.invoiced, r.payable) == ("awaiting_invoice", (), 0, usd("0.00"))
    assert "accrue it at the PO price (2,090.00 USD)" in r.notes[0]


def test_nothing_billed_nothing_counted():
    assert run(LAMP, [], None, closed=False).status == "awaiting_receipt"
    assert "chase the factory" in run(LAMP, [], None, closed=True).notes[0]


def test_over_outside_tolerance_pays_what_was_billed_and_accepts_nothing():
    r = run(LAMP, [inv(LAMP, 100)], got(110))
    (v,) = r.variances
    assert (r.status, v.kind, v.quantity, v.amount, v.within_tolerance) == (
        "over", "quantity_over", 10, usd("220.00"), False)
    assert (r.payable_quantity, r.payable, r.accepted_unbilled) == (100, usd("2200.00"), 0)


def test_a_small_short_is_matched_with_the_variance_recorded():
    r = run(OAK, [inv(OAK, 240)], got(237))       # 1.25%, 145.50 USD
    (v,) = r.variances
    assert (r.status, v.within_tolerance, v.amount, r.payable, r.disputed) == (
        "matched", True, usd("145.50"), usd("11494.50"), usd("145.50"))


def test_the_third_and_fourth_variance_in_90_days():
    recent = (RECEIVED_ON - timedelta(days=10), RECEIVED_ON - timedelta(days=40))
    assert run(OAK, [inv(OAK, 240)], got(237), recent=recent).status == "matched"
    r = run(OAK, [inv(OAK, 240)], got(237), recent=recent + (RECEIVED_ON - timedelta(days=89),))
    assert r.status == "short" and "already has 3" in r.variances[0].reason


def test_the_window_is_the_90_days_before_the_variance():
    on = RECEIVED_ON
    assert engine.recent_count((on - timedelta(days=90),), on, 90) == 0
    assert engine.recent_count((on - timedelta(days=89),), on, 90) == 1
    assert engine.recent_count((on,), on, 90) == 1
    assert engine.recent_count((on + timedelta(days=1),), on, 90) == 0


def test_price_above_po_by_1_percent_exactly_is_outside():
    r = run(LAMP, [inv(LAMP, 100, "22.22", "2222.00")], got(100))
    (v,) = r.variances
    assert (r.status, v.kind, v.amount, v.percent_bp, v.direction, v.within_tolerance) == (
        "price_variance", "price", usd("22.00"), 100, "invoice_above_po", False)
    assert (r.payable, r.disputed) == (usd("2200.00"), usd("22.00"))     # pay at the PO price


def test_price_just_under_1_percent_is_paid_as_billed():
    r = run(LAMP, [inv(LAMP, 100, amount="2221.99")], got(100))
    (v,) = r.variances
    assert (r.status, v.within_tolerance, r.payable, r.disputed) == ("matched", True, usd("2221.99"), usd("0.00"))


def test_price_under_1_percent_but_50_dollars_is_outside():
    po = replace(OAK, ordered=10_000, unit_price=usd("100.00"))
    r = run(po, [inv(po, 10_000, amount="1000050.00")], got(10_000))
    (v,) = r.variances
    assert (v.amount, v.percent_bp, v.within_tolerance) == (usd("50.00"), 0, False)      # 0.005%
    r = run(po, [inv(po, 10_000, amount="1000049.99")], got(10_000))
    assert r.variances[0].within_tolerance is True


def test_invoice_below_the_po_price_is_recorded_and_paid_as_billed():
    r = run(LAMP, [inv(LAMP, 100, "20.00")], got(100))
    (v,) = r.variances
    assert (v.direction, v.within_tolerance, r.status) == ("invoice_below_po", False, "price_variance")
    assert (r.payable, r.disputed) == (usd("2000.00"), usd("0.00"))       # never pay more than billed


def test_billed_over_the_order():
    r = run(LAMP, [inv(LAMP, 110)], got(110))
    (v,) = r.variances
    assert (r.status, v.kind, v.quantity, v.percent_bp, v.within_tolerance) == (
        "billed_over_order", "billed_over_order", 10, 1000, False)
    assert (r.payable_quantity, r.payable, r.disputed) == (100, usd("2200.00"), usd("220.00"))


def test_billed_less_than_ordered_is_open_on_the_order_not_a_variance():
    r = run(LAMP, [inv(LAMP, 60)], got(60))
    assert (r.status, r.variances) == ("matched", ())
    assert "40 of 100 not billed yet" in r.notes[0]


def test_two_invoices_for_one_line_add_up():
    r = run(LAMP, [inv(LAMP, 60, doc=1), inv(LAMP, 40, doc=2)], got(95))
    assert (r.invoiced, r.invoiced_amount, r.status, r.disputed) == (100, usd("2200.00"), "short", usd("110.00"))


def test_an_invoice_in_another_currency_is_never_accepted_alone():
    r = run(LAMP, [inv(LAMP, 100, cur="CNY", price="157.00")], got(100))
    (v,) = r.variances
    assert (r.status, v.kind, v.within_tolerance, r.payable, r.invoiced) == (
        "price_variance", "currency", False, usd("0.00"), 0)


def test_two_way_needs_no_receipt():
    po = replace(LAMP, mode="two_way")
    r = run(po, [inv(po, 100)], None, closed=False)
    assert (r.status, r.mode, r.payable, r.received) == ("matched", "two_way", usd("2200.00"), None)
    assert run(po, [], None).status == "awaiting_invoice"
    r = run(po, [inv(po, 110)])
    assert (r.status, r.payable_quantity) == ("billed_over_order", 100)


def test_mode_must_be_one_of_two():
    with pytest.raises(ValueError):
        replace(LAMP, mode="one_way")


def test_supplier_units_are_converted_before_comparing_with_the_count():
    # Billed in dozens at 240.00 a dozen; the warehouse counts pieces.
    po = PoLine("PO-1050", 1, "FSLY", "LY-CP-0100", "COASTER-OAK", 120, usd("240.00"), base_per_uom=12)
    r = run(po, [inv(po, 10)], got(114))
    (v,) = r.variances
    assert (r.invoiced, v.kind, v.quantity, v.amount, v.percent_bp) == (120, "quantity_short", 6, usd("120.00"), 500)
    assert (r.payable, r.disputed) == (usd("2280.00"), usd("120.00"))


def test_not_on_po_is_never_accepted():
    extra = InvoiceLine(1, "LY-CI-260918", 3, "LY-PK-0001", 1, usd("85.00"), usd("85.00"), date(2026, 10, 18))
    r = engine.not_on_po("PO-1042", "FSLY", "UNMAPPED:LY-PK-0001", (extra,))
    (v,) = r.variances
    assert (r.status, r.line_no, r.line_key, r.disputed, v.within_tolerance) == (
        "not_on_po", None, "x-LY-PK-0001", usd("85.00"), False)


# ---- properties ------------------------------------------------------------------------------------------------

@settings(max_examples=300)
@given(ordered=st.integers(1, 5000), billed_pct=st.integers(50, 120), received_pct=st.integers(0, 130),
       price_minor=st.integers(1, 100_000), closed=st.booleans(), damaged=st.integers(0, 20))
def test_never_pay_for_more_than_arrived_or_was_billed_and_the_invoice_is_accounted_for(
        ordered, billed_pct, received_pct, price_minor, closed, damaged):
    po = replace(LAMP, ordered=ordered, unit_price=Money(price_minor, "USD"))
    billed = max(1, ordered * billed_pct // 100)
    received = ordered * received_pct // 100
    r = run(po, [inv(po, billed)], got(received, min(damaged, received)), closed=closed)
    assert r.payable_quantity <= min(received, billed)
    if any(v.kind == "billed_over_order" and not v.within_tolerance for v in r.variances):
        assert r.payable_quantity <= ordered
    assert r.payable.minor + r.disputed.minor == r.invoiced_amount.minor       # price accepted: same price
    for v in r.variances:
        assert v.amount.minor >= 0 and (v.percent_bp or 0) >= 0
    assert r.status in ("matched", "partial", "awaiting_receipt", "short", "over", "billed_over_order")
    if r.status == "matched":
        assert all(v.within_tolerance for v in r.variances)


@given(st.permutations(["a", "b", "c"]))
def test_the_inputs_hash_depends_on_what_was_matched_not_on_python_objects(_):
    a = LineInputs(LAMP, (inv(LAMP, 100),), got(95), True)
    b = LineInputs(LAMP, (inv(LAMP, 100),), got(95), True)
    assert engine.inputs_hash(a, TOLERANCES, STUB_RATES) == engine.inputs_hash(b, TOLERANCES, STUB_RATES)
    v2 = replace(a, received=Received(95, 0, (("task-1", 2),), RECEIVED_ON))
    assert engine.inputs_hash(v2, TOLERANCES, STUB_RATES) != engine.inputs_hash(a, TOLERANCES, STUB_RATES)
    tighter = replace(TOLERANCES, quantity=replace(TOLERANCES.quantity, max_bp=100))
    assert engine.inputs_hash(a, tighter, STUB_RATES) != engine.inputs_hash(a, TOLERANCES, STUB_RATES)


def test_tolerances_serialize_for_the_record():
    assert TOLERANCES.as_json() == {"version": "decision-rights-v1",
                                    "quantity": {"max_bp": 200, "max_usd_minor": 20000, "max_recent": 3,
                                                 "window_days": 90},
                                    "price": {"max_bp": 100, "max_usd_minor": 5000}}
    assert tolerance.bp_text(150) == "1.50%"
