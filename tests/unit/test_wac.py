"""Day 14: weighted average cost, the pure rules (truemargin/inventory/wac.py) and the landed
cost stand-in (truemargin/inventory/landed_stub.py). The same rules in Postgres are tested in
tests/db/test_wac.py."""
import json
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.support.duty_book import book
from truemargin import margin
from truemargin.duty.estimate import EntryLine, estimate as duty_estimate
from truemargin.inventory import landed_stub, wac
from truemargin.inventory.landed_stub import NotReady, Shipment, SkuLine
from truemargin.money import Money

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "example" / "wac_lamps.json").read_text())
LAMP = "LAMP-CER-SAGE"
SHP_1042_LAMPS = 302029          # 95 lamps from SHP-1042 at the day 8 estimate (tests/db/test_wac.py builds it)
SHP_1057_LAMPS = 445226          # 120 lamps from SHP-1057 (below)


def usd(s: str) -> Money:
    return Money.of(s, "USD")


def shp_1057() -> Shipment:
    f = FIXTURE["shp_1057"]
    ln = f["lines"][0]
    return Shipment(f["shipment_ref"], f["mode"], (SkuLine(
        ln["sku"], ln["received"], ln["damaged"], usd(ln["goods"]), Decimal(ln["volume"]),
        date.fromisoformat(f["invoice_date"]), usd(ln["duty"]), usd(ln["entered"])),),
        date.fromisoformat(f["entry_date"]))


def lamp_book() -> tuple[wac.Book, wac.Movement, wac.Movement]:
    """The planted timeline: SHP-1042's lamps, 60 sold, SHP-1057's lamps, 30 more sold."""
    b = wac.Book()
    first = b.receive(LAMP, "SHP-1042", 95, SHP_1042_LAMPS)
    sales = FIXTURE["sales"]
    for s in sales[:5]:
        b.issue(LAMP, s["ref"], s["units"])
    second = b.receive(LAMP, "SHP-1057", 120, SHP_1057_LAMPS)
    for s in sales[5:]:
        b.issue(LAMP, s["ref"], s["units"])
    return b, first, second


# ---------------------------------------------------------------- the basic moves

def test_a_receipt_moves_the_average_towards_its_cost_by_units():
    pos = wac.Position(LAMP, 35, 111274)
    m = wac.receive(pos, "SHP-1057", 120, SHP_1057_LAMPS)
    assert (m.after.on_hand, m.after.value_minor) == (155, 556500)
    assert pos.unit_cost == Decimal("31.7926")
    assert m.after.unit_cost == Decimal("35.9032")
    assert Decimal("31.7926") < m.after.unit_cost < Decimal("37.1022")     # between the two costs, nearer the bigger lot


def test_an_issue_takes_the_average_rounded_half_even_once():
    pos = wac.Position(LAMP, 95, SHP_1042_LAMPS)
    m = wac.issue(pos, "orders:2026-11-27", 14)
    assert m.value_minor == -44510                     # 302029 * 14 / 95 = 44509.6
    assert m.after == wac.Position(LAMP, 81, 302029 - 44510)
    assert wac.share_half_even(5, 1, 2) == 2 and wac.share_half_even(7, 1, 2) == 4     # .5 goes to even


def test_the_last_unit_out_takes_whatever_value_is_left():
    pos = wac.Position(LAMP, 3, 1000)
    a = wac.issue(pos, "a", 1)
    b = wac.issue(a.after, "b", 1)
    c = wac.issue(b.after, "c", 1)
    assert [-x.value_minor for x in (a, b, c)] == [333, 334, 333]
    assert c.after == wac.Position(LAMP, 0, 0)


def test_selling_more_than_is_on_hand_is_refused():
    b, _, _ = lamp_book()
    assert b.position(LAMP).on_hand == 125
    hotel = FIXTURE["refused_order"]
    with pytest.raises(wac.Refused, match="issuing 130, 125 on hand"):
        b.issue(LAMP, hotel["ref"], hotel["units"])
    assert b.position(LAMP).on_hand == 125                # nothing moved


@pytest.mark.parametrize("units,value", [(0, 100), (-1, 100), (5, -1)])
def test_a_receipt_needs_units_and_a_cost_that_is_not_negative(units, value):
    with pytest.raises(wac.Refused):
        wac.receive(wac.Position(LAMP), "r", units, value)


def test_adjustments_out_at_the_average_in_at_a_value_given():
    pos = wac.Position("THROW-LIN-130", 400, 454576)
    lost = wac.adjust(pos, "count:2026-12-31", -2)
    assert lost.value_minor == -2273 and lost.after.on_hand == 398       # day 15's count
    found = wac.adjust(lost.after, "count:found", 1, 1136)
    assert found.after == wac.Position("THROW-LIN-130", 399, 454576 - 2273 + 1136)
    with pytest.raises(wac.Refused):
        wac.adjust(wac.Position("X", 0, 0), "r", 0, 100)                 # no value without units


# ---------------------------------------------------------------- the lamp timeline

def test_the_planted_timeline_values_the_lamps_at_each_point():
    b, first, second = lamp_book()
    assert first.after.unit_cost == Decimal("31.7925")
    assert second.before == wac.Position(LAMP, 35, 111274)          # 60 sold between the shipments
    assert second.after.unit_cost == Decimal("35.9032")
    assert b.position(LAMP) == wac.Position(LAMP, 125, 448790)
    assert b.position(LAMP).unit_cost == Decimal("35.9032")         # an issue does not move the average
    sold = -sum(m.value_minor for m in b.movements if m.kind == wac.ISSUE)
    assert sold == 302029 + 445226 - 448790 == 298465                # COGS 2,984.65 for 90 lamps


def test_a_layer_still_on_hand_shrinks_with_every_sale_after_it():
    b, first, second = lamp_book()
    assert b.still_on_hand(first) == Fraction(875, 31)              # 95 * 35/95 * (155-30)/155 ... = 28.2258
    assert b.still_on_hand(second) == Fraction(120 * 125, 155)       # 96.77
    assert b.still_on_hand(first) + b.still_on_hand(second) == 125   # the layers make up the shelf


def test_the_late_freight_bill_lands_mostly_on_lamps_already_sold():
    b, first, _ = lamp_book()
    m = b.true_up(first, "bill:BWF-INV-26-4471", 1928)               # the lamps' share of the 285.00
    assert (m.value_minor, m.sold_minor) == (573, 1355)
    assert m.value_minor + m.sold_minor == 1928
    assert m.after == wac.Position(LAMP, 125, 448790 + 573)
    assert m.after.unit_cost == Decimal("35.9490")


def test_with_one_layer_the_split_is_day_19s_true_up():
    """Before SHP-1057 arrives the shelf is one layer, and day 19's margin.true_up agrees."""
    b = wac.Book()
    first = b.receive(LAMP, "SHP-1042", 95, SHP_1042_LAMPS)
    for s in FIXTURE["sales"][:5]:
        b.issue(LAMP, s["ref"], s["units"])
    m = b.true_up(first, "bill", 1928)
    layer = margin.Layer("SHP-1042", LAMP, date(2026, 11, 24), 95, usd("3020.29"), Decimal("1"))
    sold = [margin.SoldLine("o", "1", LAMP, 60)]
    day19 = margin.true_up(usd("19.28"), [layer], sold).skus[0]
    assert (m.value_minor, m.sold_minor) == (day19.to_inventory.minor, day19.to_cogs.minor) == (710, 1218)


def test_two_layers_is_where_wac_and_a_sold_count_differ():
    """Counting sales since the receipt (margin.true_up) gives SHP-1042's whole 90 sold lamps to it.
    Under WAC 30 of those sales came out of a pool that was mostly SHP-1057's lamps."""
    b, first, _ = lamp_book()
    m = b.true_up(first, "bill", 1928)
    layer = margin.Layer("SHP-1042", LAMP, date(2026, 11, 24), 95, usd("3020.29"), Decimal("1"))
    day19 = margin.true_up(usd("19.28"), [layer], [margin.SoldLine("o", "1", LAMP, 90)]).skus[0]
    assert (day19.to_inventory.minor, day19.to_cogs.minor) == (101, 1827)
    assert (m.value_minor, m.sold_minor) == (573, 1355)


def test_an_empty_shelf_sends_the_whole_true_up_to_sold():
    b = wac.Book()
    r = b.receive(LAMP, "SHP-1042", 95, SHP_1042_LAMPS)
    b.issue(LAMP, "all", 95)
    m = b.true_up(r, "bill", 1928)
    assert (m.value_minor, m.sold_minor) == (0, 1928)
    assert m.after == wac.Position(LAMP, 0, 0)


def test_a_credit_bigger_than_the_stock_is_refused():
    b = wac.Book()
    r = b.receive(LAMP, "SHP-1042", 2, 100)
    with pytest.raises(wac.Refused, match="more than the stock"):
        b.true_up(r, "credit", -300)


def test_a_credit_comes_off_both_sides():
    assert wac.split(-1928, 95, Fraction(35)) == (-710, -1218)


@pytest.mark.parametrize("share,units,left,expected", [
    (1, 2, Fraction(1), (1, 0)),          # 0.5 / 0.5: same remainder, same weight, "on_hand" sorts first
    (3, 4, Fraction(2), (2, 1)),
    (2, 3, Fraction(1), (1, 1)),          # 0.67 / 1.33: bigger remainder wins
    (1, 3, Fraction(1), (0, 1)),          # 0.33 / 0.67
])
def test_split_ties_follow_margin_allocate(share, units, left, expected):
    ours = wac.split(share, units, left)
    assert ours == expected
    theirs = margin.allocate(Money(share, "USD"), {"on_hand": int(left), "sold": units - int(left)})
    assert ours == (theirs.get("on_hand", Money(0, "USD")).minor, theirs.get("sold", Money(0, "USD")).minor)


# ---------------------------------------------------------------- agreement with day 19

ops = st.lists(st.one_of(
    st.tuples(st.just("in"), st.integers(1, 500), st.integers(0, 5_000_000)),
    st.tuples(st.just("out"), st.integers(1, 300))), min_size=1, max_size=40)


@settings(max_examples=300, deadline=None)
@given(ops)
def test_issues_cost_what_margin_pool_says_they_cost(events):
    b = wac.Book()
    pool = margin.Pool(LAMP, 0, Money(0, "USD"))
    for e in events:
        if e[0] == "in":
            b.receive(LAMP, "r", e[1], e[2])
            pool = margin.Pool(LAMP, pool.units + e[1], pool.value + Money(e[2], "USD"))
            continue
        if e[1] > pool.units:
            with pytest.raises(wac.Refused):
                b.issue(LAMP, "o", e[1])
            continue
        m = b.issue(LAMP, "o", e[1])
        cost, pool = pool.take(e[1])
        assert -m.value_minor == cost.minor
        assert (b.position(LAMP).on_hand, b.position(LAMP).value_minor) == (pool.units, pool.value.minor)
    assert b.position(LAMP).value_minor >= 0


@settings(max_examples=300, deadline=None)
@given(st.integers(1, 400), st.integers(-200_000, 200_000), st.lists(st.integers(1, 50), max_size=10),
       st.integers(1, 1_000_000))
def test_one_layer_true_up_matches_margin_true_up(units, share, sales, value):
    b = wac.Book()
    r = b.receive(LAMP, "SHP", units, value)
    sold = 0
    for s in sales:
        if sold + s <= units:
            b.issue(LAMP, "o", s)
            sold += s
    if b.position(LAMP).on_hand == 0:
        return                                   # empty shelf: all to sold, tested above
    if b.position(LAMP).value_minor + wac.split(share, units, b.still_on_hand(r))[0] < 0:
        return                                   # a credit bigger than the stock: refused, tested above
    m = b.true_up(r, "bill", share)
    layer = margin.Layer("SHP", LAMP, date(2026, 11, 24), units, Money(value, "USD"), Decimal("1"))
    day19 = margin.true_up(Money(share, "USD"), [layer], [margin.SoldLine("o", "1", LAMP, sold)] if sold else []).skus[0]
    assert (m.value_minor, m.sold_minor) == (day19.to_inventory.minor, day19.to_cogs.minor)


@settings(max_examples=200, deadline=None)
@given(ops, st.integers(-100_000, 100_000))
def test_layers_always_add_up_to_the_shelf_and_a_true_up_to_its_share(events, share):
    b = wac.Book()
    receipts = []
    for e in events:
        if e[0] == "in":
            receipts.append(b.receive(LAMP, f"r{len(receipts)}", e[1], e[2]))
        elif e[1] <= b.position(LAMP).on_hand:
            b.issue(LAMP, "o", e[1])
    if not receipts:
        return
    assert sum(b.still_on_hand(r) for r in receipts) == b.position(LAMP).on_hand
    r = receipts[0]
    to_stock, to_sold = wac.split(share, r.units, b.still_on_hand(r))
    assert to_stock + to_sold == share


# ---------------------------------------------------------------- the same lamps, other methods

EVENTS = [("in", 95, SHP_1042_LAMPS), ("out", 60), ("in", 120, SHP_1057_LAMPS), ("out", 30)]


def test_weighted_average_fifo_and_standard_cost_on_the_same_lamps():
    w, f, s = wac.weighted(EVENTS), wac.fifo(EVENTS), wac.standard(EVENTS, 3200)
    assert (w.cogs_minor, w.ending_minor) == (298465, 448790)
    assert (f.cogs_minor, f.ending_minor) == (286133, 461122)
    assert (s.cogs_minor, s.ending_minor, s.variance_minor) == (288000, 400000, 59255)
    for m in (w, f, s):
        assert m.ending_units == 125
    assert w.cogs_minor + w.ending_minor == f.cogs_minor + f.ending_minor == 302029 + 445226
    assert s.cogs_minor + s.ending_minor + s.variance_minor == 302029 + 445226
    assert w.unit_cost == Decimal("35.9032") and f.unit_cost == Decimal("36.8898")


# ---------------------------------------------------------------- the landed cost stand-in

def test_shp_1057_lands_at_the_lcl_rate_and_day_8s_duty():
    got = landed_stub.estimate(shp_1057())[LAMP]
    assert got.goods == usd("2772.00")
    assert got.freight == usd("841.10")                    # 4.860 CBM * 135.00 + 185.00
    assert got.duty == usd("801.11")
    assert got.fees == usd("38.05")                        # MPF floor 34.58 + HMF 3.47
    assert got.total == usd("4452.26") and got.accepted_minor == SHP_1057_LAMPS
    assert got.basis["freight"].startswith("stub LCL rate")


def test_shp_1057_duty_is_what_day_8s_rate_book_gives():
    f = FIXTURE["shp_1057"]
    ln = f["lines"][0]
    est = duty_estimate([EntryLine(1, ln["htsno"], "Ceramic table lamp", "CN", usd(ln["goods"]), LAMP, f["po_number"])],
                        book=book(), entry_date=date.fromisoformat(f["entry_date"]))
    assert not est.problems
    assert est.duty == usd(ln["duty"])                     # 3.9% + Section 301 list 3 at 25%
    assert est.mpf + est.hmf == usd("38.05")


def test_damaged_units_carry_their_share_to_quarantine_not_the_average():
    s = Shipment("SHP-X", "FCL", (
        SkuLine("OAK-SIDE-NAT", 240, 3, usd("11640.00"), Decimal("40"), date(2026, 10, 24), usd("2910.00"),
                usd("11640.00")),
        SkuLine(LAMP, 95, 0, usd("2090.00"), Decimal("3"), date(2026, 10, 24), usd("635.80"), usd("2200.00"))),
        date(2026, 11, 27), "40HC", fees=usd("94.40"))
    got = landed_stub.estimate(s)
    oak = got["OAK-SIDE-NAT"]
    assert oak.accepted == 237
    assert oak.accepted_minor + oak.quarantine_minor == oak.total.minor
    assert oak.quarantine_minor == round(oak.total.minor * 3 / 240)
    assert sum(g.freight.minor for g in got.values()) == 420000      # every cent of the container


def test_yuan_goods_are_converted_at_the_invoice_date_rate():
    s = Shipment("SHP-1042", "FCL", (
        SkuLine("THROW-LIN-150", 203, 0, Money.of("17100.00", "CNY"), Decimal("1.2"), date(2026, 10, 24)),),
        date(2026, 11, 27), "40HC", rates={"CNY": Decimal("7.16")}, freight=usd("100.00"), fees=usd("0"))
    got = landed_stub.estimate(s)["THROW-LIN-150"]
    assert got.goods == usd("2388.27")
    assert "17100.00 CNY at 7.16" in got.basis["goods"]


def test_three_free_throws_lower_the_average():
    """Lin Home Textiles shipped 203 and invoiced 200: the 3 extra cost nothing but carry a
    share of nothing, so each of the 203 is a little cheaper. tests/db/test_wac.py values them."""
    shelf = wac.Position("THROW-LIN-150", 203, 287263)
    as_invoiced = wac.Position("THROW-LIN-150", 200, 287263)
    assert shelf.unit_cost == Decimal("14.1509") < as_invoiced.unit_cost == Decimal("14.3632")


def test_an_unmatched_line_takes_its_freight_share_but_gets_no_value():
    s = Shipment("SHP-Y", "LCL", (
        SkuLine("A", 10, 0, usd("100.00"), Decimal("1")),
        SkuLine("B", 10, 0, None, Decimal("1"))), date(2026, 11, 27), freight=usd("100.00"), fees=usd("0"))
    got = landed_stub.estimate(s)
    assert set(got) == {"A"} and got["A"].freight == usd("50.00")


def test_missing_inputs_are_not_ready_not_guessed():
    with pytest.raises(NotReady, match="no CNY rate"):
        landed_stub.estimate(Shipment("S", "LCL", (SkuLine("A", 1, 0, Money.of("10", "CNY"), Decimal("1")),),
                                      date(2026, 11, 27)))
    with pytest.raises(NotReady, match="container"):
        landed_stub.estimate(Shipment("S", "FCL", (SkuLine("A", 1, 0, usd("10"), Decimal("1")),),
                                      date(2026, 11, 27), "45HC"))
