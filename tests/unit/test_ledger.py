"""Day 16: double-entry rules, checked in Python before the database checks them again."""
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin import ledger
from truemargin.ledger import Entry, Line, Side
from truemargin.money import Money

D = Side.DEBIT
C = Side.CREDIT


def usd(s):
    return Money.of(s, "USD")


def entry(*lines, key="t:1"):
    return Entry(key, date(2026, 9, 5), "test", tuple(lines))


def deposit_1042():
    return entry(Line("1200", D, usd("4152.00"), po_number="PO-1042"),
                 Line("1000", C, usd("4152.00"), po_number="PO-1042"), key="manual:deposit:PO-1042")


def test_the_po_1042_deposit_balances():
    ledger.validate(deposit_1042())
    assert deposit_1042().totals() == (usd("4152.00"), usd("4152.00"))


def test_unbalanced_entry_is_refused_with_the_difference():
    e = entry(Line("1200", D, usd("4152.00")), Line("1000", C, usd("4125.00")))
    with pytest.raises(ledger.Unbalanced, match="differ by 27.00"):
        ledger.validate(e)


@pytest.mark.parametrize("lines,match", [
    ((Line("1200", D, usd("1.00")),), "at least two lines"),
    ((Line("1200", D, usd("1.00")), Line("1000", D, usd("1.00"))), "one debit and one credit"),
    ((Line("9999", D, usd("1.00")), Line("1000", C, usd("1.00"))), "not in the chart"),
    ((Line("1200", D, usd("0.00")), Line("1000", C, usd("0.00"))), "positive"),
    ((Line("2010", D, usd("1.00")), Line("1000", C, usd("1.00"))), "kept in CNY"),
    ((Line("2010", D, Money.of("7.12", "CNY")), Line("1000", C, usd("1.00"))), "needs its USD amount"),
    ((Line("1200", D, usd("1.00"), usd("1.01")), Line("1000", C, usd("1.00"))), "one amount"),
])
def test_invalid_entries(lines, match):
    with pytest.raises((ledger.Invalid, ledger.Unbalanced), match=match):
        ledger.validate(entry(*lines))


@pytest.mark.parametrize("key", ["", "ab", "has space", "x" * 201, "-leading"])
def test_bad_idempotency_keys(key):
    e = deposit_1042()
    with pytest.raises(ledger.Invalid, match="idempotency key"):
        ledger.validate(Entry(key, e.entry_date, e.description, e.lines))


def test_cny_converts_once_half_even_at_yuan_per_dollar():
    assert ledger.to_functional(Money.of("13290.00", "CNY"), Decimal("7.1250")) == usd("1865.26")
    assert ledger.to_functional(Money.of("31010.00", "CNY"), Decimal("7.1600")) == usd("4331.01")
    # 0.125 rounds to even: 0.12; 0.375 -> 0.38
    assert ledger.to_functional(Money.of("0.25", "CNY"), Decimal("2")) == usd("0.12")
    assert ledger.to_functional(Money.of("0.75", "CNY"), Decimal("2")) == usd("0.38")
    assert ledger.to_functional(usd("5.00"), Decimal("7")) == usd("5.00")
    with pytest.raises(ledger.Invalid):
        ledger.to_functional(Money.of("1.00", "CNY"), 7.125)


def test_a_cny_deposit_from_the_fixture_balances_in_usd():
    e = ledger.from_json(load_json("ledger/deposit_po1043.json"))
    ledger.validate(e)
    assert e.lines[0].amount == Money.of("13290.00", "CNY")
    assert e.lines[0].usd == usd("1865.26")
    assert ledger.foreign_balances(list(e.lines)) == {"1210": Money.of("13290.00", "CNY")}


def test_request_hash_is_stable_and_changes_with_content():
    a, b = deposit_1042(), deposit_1042()
    assert a.request_hash() == b.request_hash()
    c = entry(Line("1200", D, usd("4152.01")), Line("1000", C, usd("4152.01")), key=a.key)
    assert c.request_hash() != a.request_hash()
    assert len(a.request_hash()) == 64


def test_reversal_mirrors_every_line_and_points_back():
    r = ledger.reverse(deposit_1042(), 7, date(2026, 9, 6), reason="wrong bank account")
    assert r.key == "reversal:7" and r.reversal_of == 7 and r.source == "reversal"
    assert [(ln.account, ln.side) for ln in r.lines] == [("1200", C), ("1000", D)]
    assert "wrong bank account" in r.description
    ledger.validate(r)
    tb = ledger.trial_balance(list(deposit_1042().lines) + list(r.lines))
    assert all(b.balance == 0 for b in tb)


def test_trial_balance_columns_match_and_normal_sides():
    sale = entry(Line("1100", D, usd("118.00")), Line("4010", D, usd("12.00")),
                 Line("4000", C, usd("130.00")), key="t:sale")
    tb = {b.account.code: b for b in ledger.trial_balance(list(deposit_1042().lines) + list(sale.lines))}
    assert tb["1200"].balance == 415200
    assert tb["1000"].balance == -415200            # cash went out; negative on its normal (debit) side
    assert tb["4000"].balance == 13000
    assert tb["4010"].balance == 1200               # contra revenue: normal side is debit
    assert sum(b.debits for b in tb.values()) == sum(b.credits for b in tb.values())


def test_chart_is_well_formed():
    codes = [a.code for a in ledger.CHART]
    assert len(codes) == len(set(codes))
    assert all(ledger.ACCOUNT_CODE.match(c) for c in codes)
    assert {a.code for a in ledger.CHART if a.revalue} == {"2010"}
    assert all(a.currency != "USD" for a in ledger.CHART if a.revalue)
    assert ledger.ACCOUNTS["4020"].normal_side is D
    assert ledger.ACCOUNTS["2010"].normal_side is C


def test_json_round_trip():
    e = ledger.from_json(load_json("ledger/deposit_po1043.json"))
    back = ledger.from_json({**ledger.to_json(e), "key": e.key})
    assert back.lines == e.lines and back.request_hash() == e.request_hash()


def test_bad_json_is_invalid_not_a_crash():
    with pytest.raises(ledger.Invalid):
        ledger.from_json({"key": "k:1", "lines": []})


amounts = st.lists(st.integers(min_value=1, max_value=10**10), min_size=1, max_size=6)


@given(amounts, st.sampled_from(["1200", "1300", "1310", "5000"]))
def test_any_split_of_debits_against_one_credit_balances(parts, debit_acct):
    lines = [Line(debit_acct, D, Money(p, "USD")) for p in parts]
    lines.append(Line("1000", C, Money(sum(parts), "USD")))
    e = entry(*lines)
    ledger.validate(e)
    tb = ledger.trial_balance(list(e.lines))
    assert sum(b.debits for b in tb) == sum(b.credits for b in tb)


@given(amounts, st.integers(min_value=1, max_value=10**6))
def test_any_nonzero_difference_is_unbalanced(parts, off):
    lines = [Line("1300", D, Money(p, "USD")) for p in parts]
    lines.append(Line("2000", C, Money(sum(parts) + off, "USD")))
    with pytest.raises(ledger.Unbalanced):
        ledger.validate(entry(*lines))
