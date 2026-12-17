"""Day 28: the ops KPIs on the running example and on the hand-written history
(tests/fixtures/ops/history.json), including the problems planted in it."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin.logistics.milestones import Event, Track
from truemargin.ops import kpis

H = load_json("ops/history.json")
NOW = datetime.fromisoformat(H["now"])
D = Decimal

# SHP-1042 as the ledger has it after every event (day 17): goods at FOB per PO, the departure
# accrual, the two bills. tests/db/test_ops_kpis.py reads the same numbers from Postgres.
SHP_1042 = kpis.ShipmentCosts("SHP-1042", 1_384_000 + 619_627, {"freight": 420_000, "duty_and_fees": 569_445},
                              {"freight": 448_500, "duty_and_fees": 572_218}, {"freight": 0, "duty_and_fees": 0}, True)


def history_costs():
    return [kpis.ShipmentCosts(s["shipment_ref"], s["fob_minor"], s["estimated"], s["billed"], final=s["final"])
            for s in H["shipments"]]


# ---------------------------------------------------------------- landed cost %

def test_shp_1042_landed_cost_from_estimate_to_final():
    lc = kpis.landed_cost_pct(SHP_1042)
    assert (lc.fob_minor, lc.estimated_minor, lc.now_minor) == (2_003_627, 989_445, 1_020_718)
    assert (lc.estimated_pct, lc.now_pct, lc.jump_points) == (D("49.38"), D("50.94"), D("1.56"))
    assert lc.by_component_pct == {"duty_and_fees": D("28.56"), "freight": D("22.38")}
    assert lc.final and lc.grade == "healthy"


def test_before_the_bills_the_estimate_stands_in():
    before = kpis.ShipmentCosts("SHP-1042", 2_003_627, {"freight": 420_000, "duty_and_fees": 569_445},
                                {}, {"freight": 420_000, "duty_and_fees": 569_445})
    lc = kpis.landed_cost_pct(before)
    assert lc.now_pct == lc.estimated_pct == D("49.38") and lc.jump_points == 0 and not lc.final


def test_a_partial_bill_keeps_the_rest_of_the_accrual():
    part = kpis.ShipmentCosts("X", 1_000_000, {"freight": 300_000}, {"freight": 200_000}, {"freight": 100_000})
    assert kpis.landed_cost_pct(part).now_minor == 300_000


def test_planted_shp_1040_jumps_when_the_final_freight_bill_lands():
    by = {lc.shipment_ref: lc for lc in map(kpis.landed_cost_pct, history_costs())}
    assert by["SHP-1040"].estimated_pct == D("45.63") and by["SHP-1040"].now_pct == D("53.76")
    assert by["SHP-1040"].jump_points == D("8.13") and by["SHP-1040"].grade == "unhealthy"
    assert [r for r, lc in by.items() if lc.grade != "healthy"] == ["SHP-1040"]
    assert by["SHP-1041"].final is False                     # freight bill not in: the estimate stands in


def test_shp_1042_against_the_lanes_trailing_average():
    earlier = list(map(kpis.landed_cost_pct, history_costs()))
    # final shipments: 46.84, 46.57, 49.78, 53.76 -> 49.24; SHP-1041 is not final and is left out
    assert kpis.vs_trailing(kpis.landed_cost_pct(SHP_1042), earlier) == D("1.70")
    assert kpis.grade("landed_cost_vs_trailing_points", D("1.70")) == "healthy"
    assert kpis.vs_trailing(kpis.landed_cost_pct(SHP_1042), []) is None


def test_no_fob_value_is_refused():
    with pytest.raises(ValueError):
        kpis.landed_cost_pct(kpis.ShipmentCosts("X", 0, {"freight": 1}))
    with pytest.raises(ValueError):
        kpis.pct(1, 0)


@given(st.integers(1, 10**9), st.lists(st.integers(0, 10**8), min_size=1, max_size=5),
       st.lists(st.integers(0, 10**8), min_size=1, max_size=5))
def test_jump_is_now_minus_estimate_and_both_round_half_up(fob, est, billed):
    comps = [f"c{i}" for i in range(max(len(est), len(billed)))]
    c = kpis.ShipmentCosts("X", fob, dict(zip(comps, est)), dict(zip(comps, billed)))
    lc = kpis.landed_cost_pct(c)
    assert lc.jump_points == lc.now_pct - lc.estimated_pct
    assert abs(lc.estimated_pct - D(sum(est)) * 100 / fob) <= D("0.005")


# ---------------------------------------------------------------- days on water

def track(*events):
    t = Track()
    for i, (code, at, loc) in enumerate(events):
        t.add(Event("terminal49", f"e{i}", code, datetime.fromisoformat(at), loc))
    return t


def test_shp_1042_days_on_water_from_its_terminal49_events():
    t = track(("vessel_loaded", "2026-11-03T14:20:00+08:00", "CNYTN"),
              ("transshipment_discharged", "2026-11-08T01:10:00+09:00", "KRPUS"),
              ("vessel_discharged", "2026-12-04T11:25:00-05:00", "USEWR"))
    v = kpis.voyage("ONEU7039187", t)
    assert v.days == D("31.4") and v.transshipments == ("KRPUS",)


def test_a_milestone_only_implied_has_no_time_so_no_days():
    t = track(("vessel_discharged", "2026-12-04T11:25:00-05:00", "USEWR"))
    assert kpis.voyage("X", t).days is None


def test_a_shipment_is_at_sea_until_its_last_box_is_off():
    a = kpis.Voyage("A", None, None, D("30.5"), ())
    b = kpis.Voyage("B", None, None, D("33.1"), ())
    assert kpis.shipment_days([a, b]) == D("33.1")
    assert kpis.shipment_days([a, kpis.Voyage("C", None, None, None, ())]) is None


def test_planted_shp_1039_is_eleven_days_over_the_lane():
    days = {s["shipment_ref"]: kpis.days_between(datetime.fromisoformat(s["loaded_at"]),
                                                 datetime.fromisoformat(s["discharged_at"])) for s in H["shipments"]}
    days["SHP-1042"] = D("31.4")
    lane = kpis.lane_median(days.values())
    assert lane == D("32.5")
    over = {r: d - lane for r, d in days.items()}
    assert over["SHP-1039"] == D("11.3") and kpis.grade("days_over_lane_median", over["SHP-1039"]) == "unhealthy"
    assert [r for r, o in over.items() if kpis.grade("days_over_lane_median", o) != "healthy"] == ["SHP-1039"]
    assert H["shipments"][2]["transshipments"] == ["LKCMB"]


def test_discharged_before_loaded_is_refused():
    with pytest.raises(ValueError):
        kpis.days_between(NOW, NOW - timedelta(hours=1))


# ---------------------------------------------------------------- exceptions per supplier

def suppliers():
    every = {s["shipment_ref"] for s in H["shipments"]} | {"SHP-1042"}
    return kpis.exceptions_by_supplier(H["exceptions"], NOW, shipments_of={k: every for k in ("FSLY", "DGBW", "BWF", "KCB")})


def test_planted_dgbw_carton_math_keeps_coming_back():
    s = suppliers()["DGBW"]
    assert s.repeats == {"packing_list_errors": 5}
    assert s.reopened == 1 and s.grade == "unhealthy"
    assert s.by_owner["ops"] >= 5


def test_only_dgbw_repeats_on_three_or_more_shipments():
    found = {(sup, t) for sup, s in suppliers().items() for t, n in s.repeats.items() if n >= kpis.REPEAT_SHIPMENTS}
    assert found == {("DGBW", "packing_list_errors")}


def test_inside_tolerance_is_not_a_pattern():
    """BWF's freight bills differed on four shipments, two inside tolerance: only two count."""
    assert suppliers()["BWF"].repeats == {"freight_vs_accrual": 2}


def test_per_supplier_counts_type_owner_and_age():
    s = suppliers()
    assert {k: (v.raised, v.open) for k, v in s.items()} == {
        "DGBW": (15, 0), "FSLY": (11, 1), "BWF": (9, 1), "KCB": (2, 0)}
    assert s["FSLY"].per_shipment == D("1.83") and s["FSLY"].grade == "watch"
    assert s["FSLY"].open_by_age == {"over_7_days": 1}          # the 95 lamps, open since October
    assert s["BWF"].open_by_age == {"3_to_7_days": 1}           # SHP-1042's freight bill, reopened twice
    assert s["BWF"].reopened == 2


def test_dismissed_duplicates_are_not_problems():
    rows = [r for r in H["exceptions"] if r["type"] == "duplicate_document"]
    assert rows and kpis.exceptions_by_supplier(rows, NOW) == {}


# ---------------------------------------------------------------- auto-resolve and the fleet cap

NOV_1 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def test_auto_resolve_rate_since_november():
    a = kpis.auto_resolve(H["exceptions"], NOV_1, NOW)
    assert (a.decided, a.auto, a.went_away) == (21, 8, 1)
    assert a.rate_pct == D("38.10") and a.grade == "healthy"


def test_planted_24_november_used_92_percent_of_the_fleet_cap():
    a = kpis.auto_resolve(H["exceptions"], NOV_1, NOW)
    day, used = a.peak_day
    assert (str(day), used) == ("2026-11-24", D("92.00"))
    assert kpis.grade("fleet_cap_used", used) == "unhealthy"
    assert a.cap_used_by_day[day] == 92_000 < kpis.FLEET_CAP_MINOR


def test_a_rematch_that_cleared_it_is_neither_auto_nor_a_decision():
    row = next(r for r in H["exceptions"] if r["resolution"] == "cleared_by_rematch")
    assert not kpis.is_auto(row)
    assert kpis.auto_resolve([row], NOV_1, NOW).rate_pct is None


def test_cap_day_is_new_york_time():
    late = {"status": "resolved", "resolution": "accepted_variance", "resolved_by": "system:decision-rights",
            "resolved_at": "2026-11-25T03:30:00+00:00", "amount_usd_minor": 5000}
    assert list(kpis.auto_resolve([late], NOV_1, NOW).cap_used_by_day) == [datetime(2026, 11, 24).date()]


def test_rates_too_low_and_too_high_are_both_flagged():
    assert kpis.grade("auto_resolve_rate_low", D("3")) == "unhealthy"
    assert kpis.grade("auto_resolve_rate_high", D("70")) == "unhealthy"
    assert kpis.grade("auto_resolve_rate_low", D("30")) == kpis.grade("auto_resolve_rate_high", D("30")) == "healthy"


# ---------------------------------------------------------------- margin movement

def movements():
    return [kpis.order_movement(o["order_id"], o["name"], o["sold_at"], o["versions"]) for o in H["orders"]]


def test_planted_november_margins_moved_when_shp_1040s_bill_landed():
    by = {p.period: p for p in kpis.margin_by_period(movements())}
    assert (by["2026-10"].moved_minor, by["2026-10"].moved_pct, by["2026-10"].grade) == (-254, D("-0.39"), "healthy")
    assert (by["2026-11"].moved_minor, by["2026-11"].moved_pct, by["2026-11"].grade) == (-3820, D("-4.36"), "unhealthy")


def test_december_from_day_19_keeps_refunds_apart_from_true_ups():
    """Day 19's five December orders: #1004 was refunded and then trued up, #1005 sold after the bill."""
    dec = [("#1001", [14432, 14206], ["sale", "true_up"]), ("#1002", [7015, 7008], ["sale", "true_up"]),
           ("#1003", [13700, 13592], ["sale", "true_up"]), ("#1004", [8096, 1196, 1135], ["sale", "refund", "true_up"])]
    orders = [kpis.order_movement(n, n, "2026-12-10T15:00:00+00:00",
                                  [{"version": i + 1, "kind": "estimated" if i == 0 else "final", "cause": c,
                                    "contribution_minor": v} for i, (v, c) in enumerate(zip(vals, causes))])
              for n, vals, causes in dec]
    orders.append(kpis.order_movement("#1005", "#1005", "2026-12-29T15:00:00+00:00",
                                      [{"version": 1, "kind": "final", "cause": "sale", "contribution_minor": 11462}]))
    [p] = kpis.margin_by_period(orders)
    assert (p.orders, p.estimated_minor, p.moved_minor, p.refunds_minor) == (5, 43243, -402, -6900)
    assert p.moved_pct == D("-0.93") and p.grade == "healthy"


def test_the_first_version_must_be_the_sale():
    with pytest.raises(ValueError):
        kpis.order_movement("x", "x", NOW, [{"version": 1, "kind": "final", "cause": "true_up", "contribution_minor": 1}])
