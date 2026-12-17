"""Day 19: contribution margin per order, estimated at sale and final after the freight bill."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from integrations.shopify_events import events as shopify
from lambdas.sales.handler import COSTS
from tests.support.sales import FREIGHT_VARIANCE, december, layers, pools
from truemargin import ledger, margin
from truemargin.ledger import Side
from truemargin.margin import usd
from truemargin.money import Money

D, C = Side.DEBIT, Side.CREDIT


def dollars(s):
    return Money.of(s, "USD")


def orders():
    return [shopify.order(shopify.from_eventbridge(e).payload) for e in december()
            if e["detail"]["metadata"]["X-Shopify-Topic"] == "orders/create"]


def sell(order, stock):
    cogs = {}
    for ln in order.lines:
        cogs[ln.line_id], stock[ln.sku] = stock[ln.sku].take(ln.quantity)
    return cogs


# ---- allocate

def test_allocate_adds_up_and_gives_the_odd_cent_to_the_largest_remainder():
    parts = margin.allocate(dollars("100.00"), {"a": 1, "b": 1, "c": 1})
    assert sorted(p.minor for p in parts.values()) == [3333, 3333, 3334]
    assert sum(p.minor for p in parts.values()) == 10000


def test_allocate_is_the_same_every_time_and_splits_a_credit():
    w = {"x": Decimal("2.160"), "y": Decimal("1.560"), "z": Decimal("49.440")}
    assert margin.allocate(dollars("-10.01"), w) == margin.allocate(dollars("-10.01"), dict(reversed(w.items())))
    assert sum(p.minor for p in margin.allocate(dollars("-10.01"), w).values()) == -1001


def test_allocate_refuses_to_lose_money():
    with pytest.raises(ledger.Invalid):
        margin.allocate(dollars("1.00"), {"a": 0})
    with pytest.raises(ledger.Invalid):
        margin.allocate(dollars("1.00"), {"a": -1, "b": 2})
    assert margin.allocate(usd(0), {}) == {}


@given(st.integers(-10**9, 10**9), st.lists(st.integers(0, 10**6), min_size=1, max_size=12).filter(any))
def test_allocate_always_ties_to_the_cent(total, weights):
    parts = margin.allocate(usd(total), {f"k{i}": w for i, w in enumerate(weights)})
    assert sum(p.minor for p in parts.values()) == total
    assert all(abs(p.minor) <= abs(total) for p in parts.values())


# ---- weighted average cost

def test_cogs_at_the_average_and_the_last_unit_takes_what_is_left():
    p = margin.Pool("OAK-SIDE-NAT", 240, dollars("18624.49"))
    assert p.cost_of(2) == dollars("155.20")             # 77.6020... x 2
    cost, rest = p.take(239)
    assert cost + rest.cost_of(1) == dollars("18624.49")
    with pytest.raises(ledger.Invalid, match="selling 241, 240 on hand"):
        p.cost_of(241)


@given(st.integers(1, 500), st.integers(1, 10**8), st.lists(st.integers(1, 20), min_size=1, max_size=30))
def test_selling_everything_takes_exactly_what_the_stock_cost(units, value, sales):
    pool = margin.Pool("S", units, usd(value))
    taken = 0
    for q in sales:
        if q > pool.units:
            break
        c, pool = pool.take(q)
        taken += c.minor
    if pool.units:
        c, pool = pool.take(pool.units)
        taken += c.minor
    assert taken == value and pool.value == usd(0)


# ---- the Shopify order

def test_order_1001_reads_the_discount_code_off_each_line():
    o = orders()[0]
    assert o.name == "#1001" and o.created_at.tzinfo is not None
    assert [(ln.sku, ln.quantity, ln.price, ln.discount) for ln in o.lines] == [
        ("OAK-SIDE-NAT", 2, dollars("189.00"), dollars("37.80")),
        ("LAMP-CER-SAGE", 1, dollars("69.00"), dollars("6.90"))]
    assert o.product_sales == dollars("447.00") and o.discounts == dollars("44.70")
    assert o.charged == dollars("402.30")                 # tax (35.70) is not in it


def test_estimated_margin_at_sale_for_1001():
    stock = pools()
    o = orders()[0]
    m = margin.estimate(o, sell(o, stock), COSTS)
    assert m.kind == margin.ESTIMATED and m.cause == margin.SALE and m.version == 1
    assert m.cogs == dollars("186.51")                    # 2 x 77.60 + 31.31 at the landed average
    assert m.shipping_cost == dollars("59.50")            # 2 x 24.00 + 11.50, stand-in labels
    assert m.payment_fee == dollars("11.97")              # 2.9% of 402.30 + 0.30
    assert m.net_revenue == dollars("402.30")
    assert m.contribution == dollars("144.32") and m.percent == Decimal("35.9")


def test_a_store_selling_in_another_currency_is_refused():
    o = orders()[0]
    with pytest.raises(ledger.Invalid, match="sells in CAD"):
        margin.estimate(margin.Order(o.order_id, o.name, o.created_at, o.lines, currency="CAD"), {}, COSTS)


def test_the_sale_entry_books_revenue_and_takes_stock_out_at_cost():
    stock = pools()
    o = orders()[0]
    cogs = sell(o, stock)
    by_sku = {"OAK-SIDE-NAT": cogs[o.lines[0].line_id], "LAMP-CER-SAGE": cogs[o.lines[1].line_id]}
    e = margin.sale_entry(o, by_sku, date(2026, 12, 6))
    assert [(ln.account, ln.side, ln.amount) for ln in e.lines] == [
        ("1100", D, dollars("402.30")), ("4010", D, dollars("44.70")), ("4000", C, dollars("447.00")),
        ("5000", D, dollars("31.31")), ("1310", C, dollars("31.31")),
        ("5000", D, dollars("155.20")), ("1310", C, dollars("155.20"))]
    assert e.key == "shopify:order:6210001001" and e.source == margin.SOURCE_SALE
    assert {ln.sku for ln in e.lines if ln.account == "1310"} == {"OAK-SIDE-NAT", "LAMP-CER-SAGE"}


def test_shipping_charged_is_revenue():
    stock = pools()
    o = orders()[1]
    e = margin.sale_entry(o, {"THROW-LIN-130": stock["THROW-LIN-130"].cost_of(1),
                              "THROW-LIN-150": stock["THROW-LIN-150"].cost_of(1)}, date(2026, 12, 9))
    assert ("4100", C, dollars("8.95")) in [(ln.account, ln.side, ln.amount) for ln in e.lines]


# ---- the true-up

def sold_before_the_bill():
    out = []
    for o in orders()[:4]:
        out += [margin.SoldLine(o.order_id, ln.line_id, ln.sku, ln.quantity) for ln in o.lines]
    return out


def test_the_freight_bill_splits_between_sold_and_on_hand_and_ties():
    t = margin.true_up(FREIGHT_VARIANCE, layers(), sold_before_the_bill(), "volume")
    assert t.to_cogs + t.to_inventory == FREIGHT_VARIANCE
    assert t.to_cogs == dollars("4.02") and t.to_inventory == dollars("280.98")
    oak = next(s for s in t.skus if s.sku == "OAK-SIDE-NAT")
    assert (oak.share, oak.sold_units, oak.on_hand_units, oak.to_cogs) == (dollars("247.12"), 3, 237, dollars("3.09"))
    assert sum(v.minor for v in t.lines.values()) == t.to_cogs.minor


def test_duty_goes_by_value():
    t = margin.true_up(dollars("100.00"), layers(), [], "value")
    by = {s.sku: s.share for s in t.skus}
    assert by["OAK-SIDE-NAT"] == dollars("58.42")         # 11,640.00 of 19,926.27
    assert t.to_cogs == usd(0)


def test_a_bill_under_the_estimate_gives_cost_back():
    t = margin.true_up(dollars("-57.02"), layers(), sold_before_the_bill())
    assert t.to_cogs.minor < 0 and t.to_cogs + t.to_inventory == dollars("-57.02")
    e = margin.true_up_entry("trueup:x", date(2026, 12, 28), "SHP-1042", "BWF-CN-1", t)
    assert {(ln.account, ln.side) for ln in e.lines} == {("5010", C), ("1310", D)}


def test_true_up_entry_moves_only_the_sold_share():
    t = margin.true_up(FREIGHT_VARIANCE, layers(), sold_before_the_bill())
    e = margin.true_up_entry("trueup:bill:BWF-INV-26-4471", date(2026, 12, 28), "SHP-1042", "BWF-INV-26-4471", t)
    assert sum(ln.amount.minor for ln in e.lines if ln.account == "5010") == 402
    assert all(ln.shipment_ref == "SHP-1042" and ln.sku for ln in e.lines)
    assert margin.true_up_entry("k:none", date(2026, 12, 28), "SHP-1042", "B", margin.true_up(
        FREIGHT_VARIANCE, layers(), [])) is None


def test_final_margin_for_1001_after_the_bill():
    stock = pools()
    o = orders()[0]
    m = margin.estimate(o, sell(o, stock), COSTS)
    t = margin.true_up(FREIGHT_VARIANCE, layers(), sold_before_the_bill())
    share = usd(sum(v.minor for k, v in t.lines.items() if k.startswith(o.order_id + ":")))
    f = margin.revise(m, cause=margin.TRUE_UP, kind=margin.FINAL, variance=share, reason="BWF-INV-26-4471")
    assert share == dollars("2.26") and f.version == 2 and f.kind == margin.FINAL
    assert (m.contribution, f.contribution) == (dollars("144.32"), dollars("142.06"))


def test_a_refund_lowers_net_revenue_and_keeps_the_fee():
    stock = pools()
    o = orders()[3]
    m = margin.estimate(o, sell(o, stock), COSTS)
    r = margin.revise(m, cause=margin.REFUND, refunds=dollars("69.00"), reason="one lamp chipped")
    assert r.kind == m.kind and r.payment_fee == m.payment_fee
    assert m.contribution - r.contribution == dollars("69.00")
    with pytest.raises(ledger.Invalid):
        margin.revise(m, cause=margin.SALE, reason="no")


@given(st.integers(-10**7, 10**7),
       st.lists(st.tuples(st.integers(1, 300), st.integers(0, 300), st.integers(1, 10**6)), min_size=1, max_size=6),
       st.sampled_from(["volume", "value"]))
def test_every_split_ties_to_the_variance(variance, specs, basis):
    lys, sold = [], []
    for i, (units, sold_units, w) in enumerate(specs):
        sku = f"SKU-{i}"
        lys.append(margin.Layer("S", sku, date(2026, 12, 2), units, usd(units * 100), Decimal(w) / 1000, usd(w)))
        n = 0
        while n < min(sold_units, units):
            q = min(3, min(sold_units, units) - n)
            sold.append(margin.SoldLine(f"O{i}-{n}", "1", sku, q))
            n += q
    t = margin.true_up(usd(variance), lys, sold, basis)
    assert (t.to_cogs + t.to_inventory).minor == variance
    assert sum(v.minor for v in t.lines.values()) == t.to_cogs.minor
    for s in t.skus:
        assert (s.to_cogs + s.to_inventory) == s.share and s.sold_units + s.on_hand_units == next(
            ly.units for ly in lys if ly.sku == s.sku)
