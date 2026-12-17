"""Day 10: each cost spread over the lines by its own rule, to the cent, and summed per unit."""
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin.costing.allocate import METHODS, Cost, Line, Unallocatable, allocate
from truemargin.costing.engine import ESTIMATE, FINAL, basis_of, inputs_hash, landed_cost
from truemargin.freight.charges import ALLOCATIONS
from truemargin.money import Money

USD = "USD"


def usd(s):
    return Money.of(s, USD)


# SHP-1042: the PO lines, the packing lists' volume and gross weight, PO-1043 at 7.16 yuan.
LINES = [
    Line("PO-1042/1", "OAK-SIDE-NAT", 240, usd("11640.00"), 49_440_000, 3_480_000, "9403.60.8081", "PO-1042"),
    Line("PO-1042/2", "LAMP-CER-SAGE", 100, usd("2200.00"), 3_857_000, 370_500, "9405.21.6000", "PO-1042"),
    Line("PO-1043/1", "THROW-LIN-130", 400, usd("3798.88"), 2_160_000, 384_000, "6301.90.0030", "PO-1043"),
    Line("PO-1043/2", "THROW-LIN-150", 200, usd("2388.27"), 1_560_000, 255_400, "6301.90.0030", "PO-1043"),
]

QUOTE = [("ocean_freight", "volume", "2650"), ("bunker", "volume", "370"), ("dest_thc", "volume", "395"),
         ("documentation", "volume", "65"), ("customs_entry", "entry_line", "145"), ("isf", "entry_line", "35"),
         ("drayage", "volume", "450"), ("chassis", "volume", "90")]
DUTY_ESTIMATE = [("OAK-SIDE-NAT", "2910.00"), ("LAMP-CER-SAGE", "635.80"), ("THROW-LIN-130", "569.86"),
                 ("THROW-LIN-150", "358.20")]


def departure():
    costs = [Cost(code, "freight", m, usd(a), source="quote:BWF-Q-26-0915") for code, m, a in QUOTE]
    costs += [Cost("duty", "duty", "exact", usd(a), source="duty_estimate:1", sku=s) for s, a in DUTY_ESTIMATE]
    costs += [Cost("mpf", "fee", "value", usd("69.37")), Cost("hmf", "fee", "value", usd("25.03"))]
    return costs


# ---- one cost ------------------------------------------------------------------------------------

def test_the_methods_are_the_ones_freight_charges_use():
    assert set(METHODS) == set(ALLOCATIONS)


def test_freight_goes_by_volume():
    s = allocate(Cost("ocean_freight", "freight", "volume", usd("2650")), LINES)
    assert s.method == "volume" and s.fallback_from is None
    # 49.440 of 57.017 m3: the tables take 86.7% of the box and are 58% of the value
    assert s.parts == {"PO-1042/1": usd("2297.84"), "PO-1042/2": usd("179.26"),
                       "PO-1043/1": usd("100.39"), "PO-1043/2": usd("72.51")}
    assert sum(s.parts.values(), usd("0")) == usd("2650")


def test_by_value_by_weight_and_by_quantity():
    v = allocate(Cost("mpf", "fee", "value", usd("69.37")), LINES).parts
    assert v["PO-1042/1"] == usd("40.32") and sum(v.values(), usd("0")) == usd("69.37")
    w = allocate(Cost("air", "freight", "weight", usd("100")), LINES).parts
    assert w["PO-1042/1"] == usd("77.51")
    q = allocate(Cost("labels", "fee", "quantity", usd("94.00")), LINES).parts
    assert q == {"PO-1042/1": usd("24.00"), "PO-1042/2": usd("10.00"), "PO-1043/1": usd("40.00"),
                 "PO-1043/2": usd("20.00")}


def test_exact_goes_only_to_its_sku_or_hts_number():
    s = allocate(Cost("duty", "duty", "exact", usd("635.80"), sku="LAMP-CER-SAGE"), LINES)
    assert s.parts == {"PO-1042/2": usd("635.80")}
    # the 7501 enters both throws on one HTS line: split between them by value
    t = allocate(Cost("duty", "duty", "exact", usd("929.10"), htsno="6301.90.0030"), LINES)
    assert t.parts == {"PO-1043/1": usd("570.46"), "PO-1043/2": usd("358.64")}
    with pytest.raises(Unallocatable):
        allocate(Cost("duty", "duty", "exact", usd("1"), sku="NOT-HERE"), LINES)


def test_the_broker_fee_goes_by_entry_line():
    s = allocate(Cost("customs_entry", "freight", "entry_line", usd("145")), LINES)
    # three HTS numbers, three equal shares; the throws' share split by value
    assert s.parts["PO-1042/1"] == usd("48.33") and s.parts["PO-1042/2"] == usd("48.33")
    assert s.parts["PO-1043/1"] + s.parts["PO-1043/2"] == usd("48.34")
    assert sum(s.parts.values(), usd("0")) == usd("145")


def test_no_volume_falls_back_to_weight_then_value_and_says_so():
    no_volume = [Line(ln.key, ln.sku, ln.quantity, ln.goods, None, ln.weight_g, ln.htsno) for ln in LINES]
    s = allocate(Cost("drayage", "freight", "volume", usd("450")), no_volume)
    assert (s.method, s.fallback_from) == ("weight", "volume")
    bare = [Line(ln.key, ln.sku, ln.quantity, ln.goods) for ln in LINES]
    s = allocate(Cost("drayage", "freight", "volume", usd("450")), bare)
    assert (s.method, s.fallback_from) == ("value", "volume")
    r = landed_cost(bare, [Cost("drayage", "freight", "volume", usd("450"))])
    assert r.notes == ["drayage: spread by value, not volume, because a line has no volume (no packing list?)"]


def test_a_credit_is_split_too():
    s = allocate(Cost("chassis", "freight", "volume", usd("-90")), LINES)
    assert sum(s.parts.values(), usd("0")) == usd("-90") and all(p.minor <= 0 for p in s.parts.values())


def test_costs_and_lines_refuse_nonsense():
    with pytest.raises(ValueError):
        Cost("x", "freight", "by_mood", usd("1"))
    with pytest.raises(ValueError):
        Cost("duty", "duty", "exact", usd("1"))
    with pytest.raises(ValueError):
        Cost("x", "freight", "value", Money.of("1", "CNY"))
    with pytest.raises(ValueError):
        Line("a", "S", 0, usd("1"))
    with pytest.raises(ValueError):
        allocate(Cost("x", "freight", "value", usd("1")), [LINES[0], LINES[0]])
    with pytest.raises(Unallocatable):
        allocate(Cost("x", "freight", "value", usd("1")), [])


# ---- properties ------------------------------------------------------------------------------------

line_st = st.builds(
    lambda i, q, g, v, w, h: Line(f"L{i:03d}", f"SKU{i % 4}", q, Money(g, USD), v, w, h),
    st.integers(0, 999), st.integers(1, 5000), st.integers(0, 10_000_000),
    st.one_of(st.none(), st.integers(0, 80_000_000)), st.one_of(st.none(), st.integers(0, 30_000_000)),
    st.sampled_from([None, "9403.60.8081", "9405.21.6000", "6301.90.0030"]))
lines_st = st.lists(line_st, min_size=1, max_size=12, unique_by=lambda ln: ln.key)


@given(lines_st, st.integers(-5_000_000, 5_000_000), st.sampled_from(["volume", "weight", "value", "quantity",
                                                                       "entry_line"]))
def test_every_cent_lands_somewhere(lines, minor, method):
    s = allocate(Cost("c", "freight", method, Money(minor, USD)), lines)
    assert sum(s.parts.values(), Money.zero(USD)) == Money(minor, USD)
    assert set(s.parts) == {ln.key for ln in lines}
    assert all((p.minor >= 0) if minor >= 0 else (p.minor <= 0) for p in s.parts.values())


@given(lines_st, st.integers(0, 5_000_000), st.sampled_from(["volume", "weight", "value", "quantity"]))
def test_no_line_is_more_than_a_cent_from_its_exact_share(lines, minor, method):
    s = allocate(Cost("c", "freight", method, Money(minor, USD)), lines)
    attr = {"volume": "volume_cm3", "weight": "weight_g", "value": None, "quantity": "quantity"}[s.method]
    w = {ln.key: (ln.goods.minor if attr is None else getattr(ln, attr)) for ln in lines}
    total = sum(w.values())
    for k, part in s.parts.items():
        assert abs(Decimal(part.minor) - Decimal(minor) * w[k] / total) < 1


@given(lines_st, st.integers(0, 5_000_000), st.randoms())
def test_the_order_of_the_lines_changes_nothing(lines, minor, rnd):
    shuffled = list(lines)
    rnd.shuffle(shuffled)
    cost = Cost("c", "freight", "volume", Money(minor, USD))
    assert allocate(cost, lines).parts == allocate(cost, shuffled).parts


@given(lines_st, st.lists(st.tuples(st.integers(0, 2_000_000), st.sampled_from(["volume", "value", "entry_line",
                                                                                 "weight", "quantity"])),
                          max_size=6))
def test_a_landed_cost_adds_up_to_the_goods_and_the_costs(lines, costs):
    cs = [Cost(f"c{i}", "freight", m, Money(a, USD)) for i, (a, m) in enumerate(costs)]
    r = landed_cost(lines, cs)
    goods = sum((ln.goods for ln in lines), Money.zero(USD))
    assert r.total("goods") == goods
    assert r.total() == goods + sum((c.amount for c in cs), Money.zero(USD))
    assert sum((k.total for k in r.skus), Money.zero(USD)) == r.total()
    assert sum(k.units for k in r.skus) == sum(ln.quantity for ln in lines)


# ---- SHP-1042 ------------------------------------------------------------------------------------

def test_the_running_example_at_departure():
    r = landed_cost(LINES, departure())
    assert r.basis == ESTIMATE and r.notes == []
    assert r.total("goods") == usd("20027.15") and r.total("freight") == usd("4200")
    assert r.total("duty") == usd("4473.86") and r.total("fee") == usd("94.40")
    oak = r.sku("OAK-SIDE-NAT")
    assert (oak.goods, oak.freight, oak.duty, oak.fees) == (usd("11640.00"), usd("3545.78"), usd("2910.00"),
                                                            usd("54.87"))
    assert oak.per_unit == Decimal("75.6277") and oak.added_per_unit == Decimal("27.1277")
    assert r.sku("LAMP-CER-SAGE").per_unit == Decimal("31.7810")
    assert r.sku("THROW-LIN-130").per_unit == Decimal("11.4395")
    assert r.sku("THROW-LIN-150").per_unit == Decimal("14.4544")


def test_freight_by_value_would_undercost_the_tables():
    by_value = [Cost(c.code, c.kind, "value" if c.method == "volume" else c.method, c.amount, sku=c.sku)
                for c in departure()]
    r = landed_cost(LINES, by_value)
    assert r.sku("OAK-SIDE-NAT").per_unit == Decimal("70.8390")          # $4.79 a table too cheap
    assert r.sku("THROW-LIN-130").per_unit == Decimal("12.9651")         # $1.53 a throw too dear


def test_free_time_accrued_is_in_the_cost_but_not_on_the_books():
    costs = departure() + [Cost("demurrage", "freight", "volume", usd("300"), source="free_time:ONEU7039187",
                                booked=False),
                           Cost("detention", "freight", "volume", usd("250"), source="free_time:ONEU7039187",
                                booked=False)]
    r = landed_cost(LINES, costs)
    assert r.total("freight") == usd("4750") and r.not_on_books == usd("550")
    assert r.sku("OAK-SIDE-NAT").not_on_books == usd("476.91")


def test_final_once_every_cost_is_a_bill_and_the_duty_is_the_7501s():
    actual = [Cost(c.code, c.kind, c.method, c.amount, "actual", c.source, c.sku) for c in departure()]
    assert basis_of(actual, duty_final=True) == FINAL
    assert basis_of(actual, duty_final=False) == ESTIMATE
    assert basis_of(actual[:-1] + [departure()[-1]], duty_final=True) == ESTIMATE
    assert basis_of([], duty_final=True) == ESTIMATE


def test_the_inputs_hash_ignores_order_and_sees_every_change():
    a = inputs_hash(LINES, departure(), False)
    assert a == inputs_hash(list(reversed(LINES)), list(reversed(departure())), False)
    assert a != inputs_hash(LINES, departure(), True)
    changed = departure()
    changed[0] = Cost("ocean_freight", "freight", "volume", usd("2651"), source="quote:BWF-Q-26-0915")
    assert a != inputs_hash(LINES, changed, False)
