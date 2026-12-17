"""Day 18: month-end revaluation and the dollars a part payment carries off the books."""
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin import fx, ledger
from truemargin.ledger import Entry, Line, Side
from truemargin.money import Money

D, C = Side.DEBIT, Side.CREDIT


def usd(s):
    return Money.of(s, "USD")


def cny(s):
    return Money.of(s, "CNY")


def brightway(carrying="4331.01", owed="31010.00"):
    return fx.OpenItem("2010", "PO-1043", "DGBW", cny(owed), usd(carrying))


def lines_of(e):
    return [(ln.account, ln.side, ln.amount, ln.usd) for ln in e.lines]


def test_october_the_yuan_got_dearer_so_the_payable_grew():
    e = fx.revaluation(date(2026, 10, 31), [brightway()], Decimal("7.122"), date(2026, 10, 30))
    assert lines_of(e) == [("2010", C, cny("0.00"), usd("23.10")), ("7010", D, usd("23.10"), usd("23.10"))]
    assert e.key == "fx:reval:2010:2026-10"
    assert e.source == fx.SOURCE and e.source_ref == "2010:2026-10"
    assert "ECB 2026-10-30" in e.description
    assert all(ln.po_number == "PO-1043" and ln.supplier_code == "DGBW" for ln in e.lines)


def test_november_it_eased_and_part_of_the_loss_comes_back():
    e = fx.revaluation(date(2026, 11, 30), [brightway("4354.11")], Decimal("7.149"), date(2026, 11, 30))
    assert lines_of(e) == [("2010", D, cny("0.00"), usd("16.44")), ("7010", C, usd("16.44"), usd("16.44"))]


def test_nothing_moved_or_nothing_owed_is_no_entry():
    assert fx.revaluation(date(2026, 10, 31), [brightway("4354.11")], Decimal("7.122"), date(2026, 10, 30)) is None
    assert fx.revaluation(date(2026, 10, 31), [brightway("0.00", "0.00")], Decimal("7.122"), date(2026, 10, 30)) is None
    assert fx.revaluation(date(2026, 10, 31), [], Decimal("7.122"), date(2026, 10, 30)) is None


def test_only_month_ends_and_only_revalued_accounts():
    with pytest.raises(ledger.Invalid, match="month end"):
        fx.revaluation(date(2026, 10, 30), [brightway()], Decimal("7.122"), date(2026, 10, 30))
    deposit = fx.OpenItem("1210", "PO-1043", "DGBW", cny("13290.00"), usd("1865.26"))
    with pytest.raises(ledger.Invalid, match="not a revalued"):
        fx.revaluation(date(2026, 10, 31), [deposit], Decimal("7.122"), date(2026, 10, 30))


def test_month_end_helpers():
    assert fx.month_end(date(2026, 2, 3)) == date(2026, 2, 28)
    assert fx.previous_month_end(date(2026, 12, 1)) == date(2026, 11, 30)
    assert fx.previous_month_end(date(2027, 1, 1)) == date(2026, 12, 31)


def test_carrying_share():
    assert fx.carrying_share(usd("4337.67"), cny("31010.00"), cny("31010.00")) == usd("4337.67")
    assert fx.carrying_share(usd("4331.01"), cny("31010.00"), cny("15505.00")) == usd("2165.50")
    with pytest.raises(ledger.Invalid):
        fx.carrying_share(usd("4331.01"), cny("31010.00"), cny("31010.01"))


def test_a_zero_amount_line_only_on_a_revalued_account():
    ok = Entry("t:z", date(2026, 10, 31), "z", (Line("2010", C, cny("0.00"), usd("1.00")),
                                                Line("7010", D, usd("1.00"))))
    ledger.validate(ok)
    for bad in ((Line("1210", C, cny("0.00"), usd("1.00")), Line("7010", D, usd("1.00"))),
                (Line("2010", C, cny("0.00"), usd("0.00")), Line("7010", D, usd("0.01")), Line("1000", C, usd("0.01"))),
                (Line("1000", C, usd("0.00"), usd("0.00")), Line("7010", D, usd("0.01")))):
        with pytest.raises(ledger.Invalid):
            ledger.validate(Entry("t:z", date(2026, 10, 31), "z", bad))


def test_the_running_example_adds_up():
    booked = ledger.to_functional(cny("31010.00"), Decimal("7.16"))
    oct_ = fx.revaluation(date(2026, 10, 31), [brightway(str(booked.as_decimal()))], Decimal("7.122"), date(2026, 10, 30))
    after_oct = booked.minor + oct_.lines[0].usd.minor
    nov = fx.revaluation(date(2026, 11, 30), [brightway(str(Money(after_oct, "USD").as_decimal()))],
                         Decimal("7.149"), date(2026, 11, 30))
    carrying = after_oct - nov.lines[0].usd.minor
    realized = usd("4364.53").minor - carrying
    assert (booked, Money(carrying, "USD"), Money(realized, "USD")) == (usd("4331.01"), usd("4337.67"), usd("26.86"))
    assert oct_.lines[0].usd.minor - nov.lines[0].usd.minor + realized == usd("4364.53").minor - booked.minor


rates = st.decimals(min_value=Decimal("6.5"), max_value=Decimal("7.8"), places=4)


@given(st.integers(min_value=1, max_value=10**9), rates, st.lists(rates, max_size=6), st.integers(min_value=1, max_value=10**9))
def test_unrealized_plus_realized_is_paid_minus_booked(foreign_minor, booking, month_ends, paid_minor):
    owed = Money(foreign_minor, "CNY")
    booked = ledger.to_functional(owed, booking)
    carrying, unrealized = booked.minor, 0
    for i, r in enumerate(month_ends):
        e = fx.revaluation(fx.month_end(date(2026, 1 + i, 1)),
                           [fx.OpenItem("2010", "PO", "S", owed, Money(carrying, "USD"))], r, date(2026, 1 + i, 1))
        if e:
            move = e.lines[0].usd.minor * (1 if e.lines[0].side is C else -1)
            carrying += move
            unrealized += move
        assert carrying == ledger.to_functional(owed, r).minor
    realized = paid_minor - fx.carrying_share(Money(carrying, "USD"), owed, owed).minor
    assert unrealized + realized == paid_minor - booked.minor
