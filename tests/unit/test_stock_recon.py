"""Day 15, pure parts: book against count, shrink, cycle counts, measured lead times, reorder points,
and the Lambda's two entry points with fakes."""
import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin.inventory import lead_time as lt
from truemargin.inventory import reconcile as rc
from truemargin.inventory import reorder as ro
from truemargin.inventory.stock import StockLevel

N, E = "Harborview 3PL - Newark", "Harborview 3PL - Elizabeth overflow"


def lvl(sku, on_hand, loc=N, bin_="A-01"):
    return StockLevel(sku=sku, location=loc, bin=bin_, on_hand=on_hand, allocated=0, available=on_hand,
                      on_order=0, in_transit=0)


# ---------------------------------------------------------------- book against count

def test_damage_bins_are_counted_apart_and_never_a_difference():
    lines = rc.compare([lvl("OAK", 137), lvl("OAK", 3, bin_="quarantine")], {"OAK": rc.Book("OAK", 137, 0)}, {"OAK"})
    (line,) = lines
    assert (line.counted, line.quarantine, line.difference) == (137, 3, 0)
    assert rc.first_look(line) == rc.MATCHED


def test_a_transfer_between_locations_changes_no_total():
    books = {"OAK": rc.Book("OAK", 237, 0)}
    before = rc.compare([lvl("OAK", 237)], books, {"OAK"})[0]
    after = rc.compare([lvl("OAK", 137), lvl("OAK", 100, loc=E, bin_="E-11")], books, {"OAK"})[0]
    assert before.difference == after.difference == 0
    assert after.by_location == {E: 100, N: 137}


def test_a_sku_in_neither_the_book_nor_the_master_is_unknown():
    (line,) = rc.compare([lvl("MIR-OAK-80", 2, bin_="SAMPLES")], {}, {"OAK"})
    assert not line.known and line.book is None and line.difference == 2
    assert rc.first_look(line) == rc.PENDING
    assert rc.confirm(line, rc.PENDING) == rc.UNKNOWN and rc.raises(rc.UNKNOWN)


def test_a_known_sku_never_received_is_at_zero_and_a_book_only_sku_is_listed():
    lines = {x.sku: x for x in rc.compare([lvl("NEW", 0)], {"GONE": rc.Book("GONE", 4, 4000)}, {"NEW", "GONE"})}
    assert lines["NEW"].book == 0 and lines["NEW"].difference == 0
    assert lines["GONE"].counted == 0 and lines["GONE"].difference == -4 and lines["GONE"].value_minor == 4000


@pytest.mark.parametrize("diff,earlier,status", [
    (0, rc.PENDING, rc.CLEARED), (0, rc.MATCHED, rc.MATCHED), (0, None, rc.MATCHED),
    (-2, rc.PENDING, rc.DIFFERENCE), (3, None, rc.DIFFERENCE)])
def test_the_second_look(diff, earlier, status):
    line = rc.Line("T", counted=10 + diff, quarantine=0, book=10, book_value_minor=11364)
    assert rc.confirm(line, earlier) == status
    assert rc.raises(status) == (status == rc.DIFFERENCE)


def test_the_first_look_never_raises():
    for counted in (0, 5, 10, 50):
        assert not rc.raises(rc.first_look(rc.Line("T", counted, 0, 10, 1000)))


def test_the_planted_throw_difference_is_valued_at_the_average():
    line = rc.Line("THROW-LIN-130", counted=398, quarantine=0, book=400, book_value_minor=454576)
    assert line.difference == -2 and line.value_minor == 2273          # 2 x 11.3644 = 22.7288, half-even


@given(st.integers(1, 10_000), st.integers(0, 10_000_000), st.integers(-10_000, 10_000))
def test_the_difference_value_is_bounded_by_the_book_value_per_unit(book, value, diff):
    line = rc.Line("X", counted=max(book + diff, 0), quarantine=0, book=book, book_value_minor=value)
    v = line.value_minor
    assert v >= 0
    if line.difference == 0:
        assert v == 0
    # never more than |diff| units at the average, rounded up by at most a cent
    assert v * book <= abs(line.difference) * value + book


def test_shrink_rate():
    assert rc.shrink_rate(2273, 454576) == Decimal("0.50")
    assert rc.shrink_rate(2273, 2772610) == Decimal("0.08")
    assert rc.shrink_rate(10, 0) == Decimal("0.00")


# ---------------------------------------------------------------- cycle counts

VALUES = {"OAK-SIDE-NAT": 6629647, "LAMP-CER-SAGE": 1920269, "THROW-LIN-130": 1704660, "THROW-LIN-150": 883015}


def test_abc_by_annual_usage_value():
    classes = {c.sku: c for c in rc.abc(VALUES)}
    assert {k: c.abc for k, c in classes.items()} == {"OAK-SIDE-NAT": "A", "LAMP-CER-SAGE": "A", "THROW-LIN-130": "B", "THROW-LIN-150": "C"}
    assert classes["OAK-SIDE-NAT"].share == Decimal("0.5952")
    assert [classes[k].every_weeks for k in ("OAK-SIDE-NAT", "THROW-LIN-130", "THROW-LIN-150")] == [4, 13, 26]


def test_the_biggest_sku_is_always_a():
    (c,) = rc.abc({"ONLY": 100})
    assert c.abc == "A"


def test_the_count_plan_counts_an_open_difference_now_and_starts_on_a_monday():
    classes = rc.abc(VALUES)
    plan = rc.schedule(classes, date(2026, 11, 30), count_now={"MIR-OAK-80"})
    assert plan[0]["week"] == "2026-11-30" and "MIR-OAK-80" in plan[0]["skus"]
    weeks = {p["week"]: p["skus"] for p in plan}
    assert sum("OAK-SIDE-NAT" in s for s in weeks.values()) == 4          # A: every 4 weeks over 13
    assert sum("THROW-LIN-150" in s for s in weeks.values()) == 1
    with pytest.raises(ValueError, match="Monday"):
        rc.schedule(classes, date(2026, 12, 1))


@given(st.dictionaries(st.text("ABCDEFGH", min_size=1, max_size=4), st.integers(0, 10**9), min_size=1, max_size=30))
def test_abc_shares_add_up_and_classes_run_a_then_b_then_c(values):
    classes = rc.abc(values)
    assert {c.sku for c in classes} == set(values)
    order = [c.abc for c in classes]
    assert order == sorted(order) and order[0] == "A"
    if sum(values.values()):
        assert abs(sum(c.share for c in classes) - 1) <= Decimal("0.0001") * len(classes)


# ---------------------------------------------------------------- lead times

DOC = load_json("example/stock_reorder.json")


def observations(supplier):
    out = []
    for h in DOC["lead_time_history"]:
        if h["supplier_code"] != supplier:
            continue
        d = {k: (date.fromisoformat(h[k]) if h.get(k) else None)
             for k in ("ordered_on", "received_on", "loaded_on", "discharged_on", "out_on")}
        out.append(lt.Observation(h["po_number"], supplier, **d, note=h.get("note", ""), source="backfill"))
    return out


def test_the_backfill_alone_measures_later_than_the_quote():
    s = lt.summary(observations("FSLY"), 75)
    assert s["laterThanQuoted"] == "4 of 4"
    assert all(o["totalDays"] > 75 for o in s["observations"])
    assert s["legsFrom"] == 4 and s["legs"]["ocean"]["mean"] == "33.0"


def test_milestones_after_the_receipt_explain_nothing():
    o = lt.Observation("PO-1042", "FSLY", date(2026, 9, 1), date(2026, 11, 24),
                       loaded_on=date(2026, 11, 3), discharged_on=date(2026, 12, 4), out_on=date(2026, 12, 10))
    assert o.total_days == 84
    assert o.legs is None and o.legs_problem == "milestone dates disagree with the order and receipt dates"
    assert lt.Observation("X", "S", date(2026, 1, 1), date(2026, 3, 1)).legs_problem == "no milestones"
    assert lt.Observation("X", "S", date(2026, 1, 1), date(2026, 3, 1),
                          loaded_on=date(2026, 2, 1)).legs_problem == "milestones missing"


def test_received_before_ordered_is_refused():
    with pytest.raises(ValueError, match="before it was ordered"):
        lt.Observation("X", "S", date(2026, 3, 1), date(2026, 1, 1))


def test_stats():
    s = lt.stats([95, 109, 88, 93, 84])
    assert (s.n, s.low, s.high) == (5, 84, 109)
    assert s.as_json() == {"n": 5, "mean": "93.8", "sd": "9.5", "min": 84, "max": 109}
    assert lt.stats([70]).sd == 0
    with pytest.raises(ValueError):
        lt.stats([])


@given(st.lists(st.integers(1, 400), min_size=1, max_size=40))
def test_stats_mean_lies_between_min_and_max(values):
    s = lt.stats(values)
    assert s.low <= s.mean <= s.high and s.sd >= 0


# ---------------------------------------------------------------- reorder points

def weeks(sku):
    rows = [r for r in DOC["demand"] if r["sku"] == sku]
    return [ro.Week(date.fromisoformat(r["week_start"]), r["units"], r["in_stock"]) for r in rows]


def test_the_lamp_reorder_point_from_measured_lead_times():
    d = ro.demand(weeks("LAMP-CER-SAGE"))
    assert ro.q(d.per_week) == "11.62"
    rp = ro.from_stats(d, lt.stats([95, 109, 88, 93, 84]), ro.z_for("0.95"))
    assert rp.point == 187 and ro.q(rp.during_lead, "0.1") == "155.6"
    assert ro.from_quote(d, 75, ro.z_for("0.95")).point == 139


def test_stockout_weeks_are_left_out_of_demand():
    d = ro.demand(weeks("THROW-LIN-150"))
    assert d.weeks_used == 10 and len(d.weeks_left_out) == 3 and ro.q(d.per_week) == "12.00"
    with_zeros = ro.demand([ro.Week(w.start, w.units) for w in weeks("THROW-LIN-150")])
    assert ro.q(with_zeros.per_week) == "9.23"


def test_spikes_are_flagged():
    d = ro.demand(weeks("THROW-LIN-130"))
    assert d.lumpy and d.spikes == ("2026-09-21", "2026-11-02")
    assert not ro.demand(weeks("LAMP-CER-SAGE")).lumpy


def test_demand_needs_two_in_stock_weeks_and_service_levels_are_known():
    with pytest.raises(ValueError):
        ro.demand([ro.Week(date(2026, 1, 5), 3), ro.Week(date(2026, 1, 12), 0, False)])
    assert ro.z_for("0.95") == Decimal("1.6449") and ro.z_for(Decimal("0.9")) == Decimal("1.2816")
    with pytest.raises(ValueError, match="service level"):
        ro.z_for("0.93")


def test_a_quote_with_no_spread_always_gives_a_lower_point_than_a_longer_measured_one():
    d = ro.demand(weeks("OAK-SIDE-NAT"))
    z = ro.z_for("0.95")
    assert ro.from_quote(d, 75, z).point == 198
    assert ro.from_stats(d, lt.stats([95, 109, 88, 93, 84]), z).point == 268


def test_the_suggestion_rounds_to_moq_and_cartons():
    d = ro.demand(weeks("LAMP-CER-SAGE"))
    rp = ro.from_stats(d, lt.stats([95, 109, 88, 93, 84]), ro.z_for("0.95"))
    s = ro.suggest(rp, 72, d, 28, 100, 5)
    assert (s.order_now, s.quantity, s.order_up_to, s.rounded_for) == (True, 165, 234, "need+carton")
    assert ro.suggest(rp, 188, d, 28, 100, 5).order_now is False
    small = ro.suggest(rp, 187, d, 28, 100, 5)
    assert small.quantity == 100 and small.rounded_for == "moq"
    with pytest.raises(ValueError):
        ro.suggest(rp, 0, d, 28, 100, 0)


@given(st.integers(-500, 2000), st.integers(0, 500), st.integers(1, 50), st.integers(0, 90),
       st.integers(1, 200), st.integers(0, 60))
def test_suggestion_invariants(position, moq, carton, review, lead, sd):
    d = ro.demand(weeks("THROW-LIN-130"))
    rp = ro.reorder_point(d, Decimal(lead), Decimal(sd), ro.z_for("0.95"))
    s = ro.suggest(rp, position, d, review, moq, carton)
    if position > rp.point:
        assert not s.order_now and s.quantity == 0
    else:
        assert s.order_now and s.quantity >= moq and s.quantity % carton == 0
        assert position + s.quantity >= s.order_up_to
        assert s.quantity - max(s.short_by, moq) < carton          # never a whole carton more than needed


@given(st.integers(1, 300), st.integers(0, 60), st.integers(0, 60))
def test_more_lead_time_spread_never_lowers_the_point(lead, sd, more):
    d = ro.demand(weeks("OAK-SIDE-NAT"))
    z = ro.z_for("0.95")
    assert ro.reorder_point(d, Decimal(lead), Decimal(sd + more), z).point >= \
        ro.reorder_point(d, Decimal(lead), Decimal(sd), z).point


# ---------------------------------------------------------------- business date

@pytest.mark.parametrize("utc,day", [
    ("2026-11-29T04:30:00+00:00", "2026-11-28"),     # 23:30 New York
    ("2026-11-29T10:59:00+00:00", "2026-11-28"),     # 05:59 still yesterday
    ("2026-11-29T11:00:00+00:00", "2026-11-29"),
    ("2026-07-01T03:30:00+00:00", "2026-06-30"),     # summer time, 23:30 EDT
])
def test_business_date(utc, day):
    from integrations.cin7.stock import business_date
    assert business_date(datetime.fromisoformat(utc)) == date.fromisoformat(day)


def test_a_naive_time_is_taken_as_utc():
    from integrations.cin7.stock import business_date
    assert business_date(datetime(2026, 11, 29, 4, 30)) == date(2026, 11, 28)


# ---------------------------------------------------------------- the Lambda

class FakeSecrets:
    def __init__(self, value):
        self.value = value
        self.asked = []

    def get_secret_value(self, SecretId):
        self.asked.append(SecretId)
        return {"SecretString": json.dumps(self.value)}


@pytest.fixture
def fn(monkeypatch):
    from lambdas.stock_recon import handler
    monkeypatch.setenv("CIN7_SECRET_ARN", "arn:aws:secretsmanager:us-east-1:111122223333:secret:cin7")
    monkeypatch.setattr(handler, "_db", object())
    return handler


def test_nightly_does_nothing_until_the_secret_is_filled(fn, monkeypatch):
    sm = FakeSecrets({"account_id": "REPLACE_ME", "application_key": "REPLACE_ME"})
    monkeypatch.setattr(fn, "_secrets", sm)
    assert fn.nightly({"source": "schedule"}) == {"status": "not_configured"}
    assert sm.asked == ["arn:aws:secretsmanager:us-east-1:111122223333:secret:cin7"]


def test_nightly_reads_each_location_stores_once_and_runs_both_looks(fn, monkeypatch, caplog):
    sm = FakeSecrets({"account_id": "acct-1", "application_key": "never-logged-key"})
    monkeypatch.setattr(fn, "_secrets", sm)
    monkeypatch.setenv("STOCK_LOCATIONS", json.dumps([N]))
    seen = {}

    def snapshot(client, locs):
        seen["locs"] = locs
        return [lvl("OAK", 1)]

    def save(db, levels, now, *, locations):
        seen["saved"] = (levels, now, locations)
        return {"snapshotId": 7, "businessDate": "2026-11-28", "outcome": "stored"}

    def nightly(db, day):
        seen["day"] = day
        return {"firstLook": {"matched": 1, "statuses": {}}, "confirm": None}

    monkeypatch.setattr(fn.cin7_stock, "snapshot", snapshot)
    monkeypatch.setattr(fn.stock_repo, "save_snapshot", save)
    monkeypatch.setattr(fn.stock_repo, "nightly", nightly)
    caplog.set_level("INFO")
    now = datetime(2026, 11, 29, 4, 30, tzinfo=timezone.utc)
    out = fn.nightly({"source": "schedule"}, client=object(), now=now)
    assert out["status"] == "ok" and out["snapshotId"] == 7
    assert seen["locs"] == [N] and seen["saved"][1] == now and seen["day"] == date(2026, 11, 28)
    assert "never-logged-key" not in caplog.text


def test_locations_default_to_both_when_the_environment_has_none(fn, monkeypatch):
    monkeypatch.delenv("STOCK_LOCATIONS", raising=False)
    assert fn.locations() == [N, E]


def _ev(route, **kw):
    return {"routeKey": route, **kw}


def test_api_routes(fn, monkeypatch):
    calls = []
    monkeypatch.setattr(fn.stock_repo, "reconciliation", lambda db, day: calls.append(("recon", day)) or {"date": str(day)})
    monkeypatch.setattr(fn.stock_repo, "reorder_view", lambda db, sku, day: calls.append(("reorder", sku, day)) or {"sku": sku})
    r = fn.api(_ev("GET /inventory/reconciliation/{date}", pathParameters={"date": "2026-11-28"}))
    assert r["statusCode"] == 200 and json.loads(r["body"]) == {"date": "2026-11-28"}
    r = fn.api(_ev("GET /inventory/{sku}/reorder", pathParameters={"sku": "LAMP"},
                   queryStringParameters={"asOf": "2026-11-28"}))
    assert r["statusCode"] == 200 and calls[-1] == ("reorder", "LAMP", date(2026, 11, 28))


def test_api_errors(fn, monkeypatch):
    from db.purchasing_repo import NotFound

    def missing(db, sku, day):
        raise NotFound("no SKU NOPE")

    def thin(db, sku, day):
        raise ValueError("need at least two in-stock weeks of sales")

    assert fn.api(_ev("GET /inventory/reconciliation/{date}", pathParameters={"date": "28/11"}))["statusCode"] == 400
    assert fn.api(_ev("GET /inventory/{sku}/reorder", pathParameters={"sku": "X"},
                      queryStringParameters={"asOf": "soon"}))["statusCode"] == 400
    assert fn.api(_ev("DELETE /inventory/{sku}"))["statusCode"] == 404
    monkeypatch.setattr(fn.stock_repo, "reorder_view", missing)
    assert fn.api(_ev("GET /inventory/{sku}/reorder", pathParameters={"sku": "NOPE"}))["statusCode"] == 404
    monkeypatch.setattr(fn.stock_repo, "reorder_view", thin)
    assert fn.api(_ev("GET /inventory/{sku}/reorder", pathParameters={"sku": "X"}))["statusCode"] == 422
