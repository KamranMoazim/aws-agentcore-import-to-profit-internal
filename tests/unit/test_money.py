from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin.money import CurrencyMismatch, Money


def test_parses_strings_into_minor_units():
    assert Money.of("48.50", "USD") == Money(4850, "USD")
    assert Money.of("1200", "JPY") == Money(1200, "JPY")


def test_refuses_floats_and_extra_decimals():
    with pytest.raises(TypeError):
        Money.of(48.5, "USD")
    with pytest.raises(ValueError):
        Money.of("48.505", "USD")
    with pytest.raises(ValueError):
        Money.of("10.5", "JPY")


def test_never_adds_two_currencies():
    with pytest.raises(CurrencyMismatch):
        Money.of("1", "USD") + Money.of("1", "CNY")


def test_split_keeps_every_cent():
    parts = Money.of("100.00", "USD").split([1, 1, 1])
    assert [p.minor for p in parts] == [3334, 3333, 3333]
    assert sum(p.minor for p in parts) == 10000


def test_percent_rounds_half_even():
    assert Money(5, "USD").percent_bp(5000) == Money(2, "USD")   # 2.5 -> 2
    assert Money(15, "USD").percent_bp(5000) == Money(8, "USD")  # 7.5 -> 8


def test_prints_like_an_invoice():
    assert str(Money.of("13840", "USD")) == "13,840.00 USD"
    assert Money.of("44300.00", "CNY").as_decimal() == Decimal("44300.00")


@given(st.integers(min_value=-10**12, max_value=10**12),
       st.lists(st.integers(min_value=0, max_value=10**6), min_size=1, max_size=20).filter(lambda w: sum(w) > 0))
def test_split_always_adds_back_and_is_fair(amount, weights):
    parts = Money(amount, "USD").split(weights)
    assert sum(p.minor for p in parts) == amount
    total_w = sum(weights)
    for p, w in zip(parts, weights):
        exact = amount * w / total_w
        assert abs(p.minor - exact) < 1 + 1e-9
