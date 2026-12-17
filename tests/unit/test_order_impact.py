"""Day 7: which orders a late container breaks. Arithmetic on dates and counts."""
from datetime import date, datetime, timezone

from truemargin.logistics.order_impact import OrderLine, impact, ships_on

D = date.fromisoformat


def line(order, created_day, sku, qty, promised):
    return OrderLine(f"gid://shopify/Order/{order}", f"#{order}",
                     datetime(2026, 11, created_day, 12, tzinfo=timezone.utc), sku, qty, D(promised))


def run(lines, on_hand=None, inbound=None, original="2026-11-28", current="2026-12-03", lead=6):
    return impact(lines=lines, on_hand=on_hand or {}, inbound=inbound or {"A": 100},
                  original_eta=D(original) if original else None, current_eta=D(current) if current else None,
                  lead_days=lead)


def test_ships_on_is_eta_plus_lead():
    assert ships_on(D("2026-12-03"), 6) == D("2026-12-09") and ships_on(None) is None


def test_stock_goes_to_the_oldest_orders_first():
    imp = run([line(2, 2, "A", 2, "2026-12-05"), line(1, 1, "A", 2, "2026-12-05")], on_hand={"A": 2})
    assert [o.order_name for o in imp.late_orders] == ["#2"]
    assert imp.skus[0].as_dict() == {"sku": "A", "onHand": 2, "openUnits": 4, "waitingUnits": 2, "inbound": 100,
                                     "shortAfterArrival": 0}


def test_newly_late_versus_already_late():
    imp = run([line(1, 1, "A", 1, "2026-12-01"),       # before: Dec 4 > Dec 1, already late
               line(2, 2, "A", 1, "2026-12-05"),       # before Dec 4 ok, now Dec 9 late
               line(3, 3, "A", 1, "2026-12-09")])      # ships the day promised: on time
    assert [(o.order_name, o.days_late, o.newly_late) for o in imp.late_orders] == [("#1", 8, False),
                                                                                     ("#2", 4, True)]
    assert len(imp.newly_late) == 1 and imp.waiting_orders == 3


def test_lines_for_skus_not_on_the_box_are_ignored():
    imp = run([line(1, 1, "B", 5, "2026-11-01")])
    assert imp.late_orders == () and imp.waiting_orders == 0


def test_an_order_the_box_does_not_cover_has_no_ship_date():
    imp = run([line(1, 1, "A", 3, "2026-12-20"), line(2, 2, "A", 2, "2026-12-20")], inbound={"A": 4})
    [o] = imp.late_orders
    assert (o.order_name, o.ships_on, o.days_late, o.lines) == ("#2", None, None, (("A", 2),))
    assert imp.notes and imp.skus[0].short_after_arrival == 1


def test_one_order_two_skus_is_one_late_order_with_the_earliest_promise():
    a = line(1, 1, "A", 1, "2026-12-06")
    b = OrderLine(a.order_id, a.order_name, a.created_at, "B", 2, D("2026-12-06"))
    imp = run([a, b], inbound={"A": 5, "B": 5})
    [o] = imp.late_orders
    assert o.lines == (("A", 1), ("B", 2)) and o.days_late == 3
    assert o.as_dict()["lines"] == [{"sku": "A", "units": 1}, {"sku": "B", "units": 2}]


def test_negative_stock_counts_as_none():
    imp = run([line(1, 1, "A", 1, "2026-12-05")], on_hand={"A": -4})
    assert imp.skus[0].on_hand == 0 and len(imp.late_orders) == 1


def test_no_eta_means_no_date_to_be_late_against():
    imp = run([line(1, 1, "A", 1, "2026-12-05")], original=None, current=None)
    assert imp.late_orders == () and imp.waiting_orders == 1
