"""Day 15 on a real Postgres: SHP-1042's stock at Harborview against day 14's book, four nights of
Cin7 counts with the planted problems, a recount that posts the adjustment, shrink, and reorder
points from the measured lead times."""
from datetime import date, datetime, timezone

import pytest

from db import exceptions_repo, purchasing_repo, stock_repo, wac_repo
from db.executor import DatabaseError
from integrations.cin7 import client as c7
from integrations.cin7 import stock as cin7_stock
from integrations.cin7.client import Cin7Client, Credentials
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_matching import billed, pass1, pass2  # noqa: F401  (fixtures)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from tests.db.test_wac import matched, valued  # noqa: F401  (fixtures)
from tests.support.replay import ReplayTransport
from truemargin import purchasing
from truemargin.exceptions import lifecycle

psycopg = pytest.importorskip("psycopg")

LAMP, OAK, T130, T150, MIRROR = "LAMP-CER-SAGE", "OAK-SIDE-NAT", "THROW-LIN-130", "THROW-LIN-150", "MIR-OAK-80"
NEWARK, ELIZ = cin7_stock.LOCATIONS
PLAN = load_json("example/stock_reorder.json")
OPS = lifecycle.Actor("ops-sam", "person", ("ops",))
CLERK = lifecycle.Actor("ap-clerk-jo", "person", ("ap_clerk",))


def read(name: str, locations=cin7_stock.LOCATIONS):
    """One night's Cin7 read through the real client, replayed from the recording."""
    rec = load_json(f"cin7/{name}")
    size = int(rec["exchanges"][0]["request"]["query"]["Limit"])       # day 11's recording pages by 3
    cl = Cin7Client(Credentials("acct", "key"), ReplayTransport(rec, c7.BASE_URL), sleep=lambda s: None,
                    page_size=size)
    levels = cin7_stock.snapshot(cl, list(locations))
    return levels, datetime.fromisoformat(rec["now"])


def night(db, day: str) -> dict:
    """What the scheduled Lambda does: store the count, first look, confirm the night before."""
    locs = (NEWARK,) if day == "2026-11-25" else cin7_stock.LOCATIONS
    levels, now = read(f"stock_on_hand_{day}.json", locs)
    saved = stock_repo.save_snapshot(db, levels, now, locations=locs)
    assert saved["businessDate"] == day
    return stock_repo.nightly(db, date.fromisoformat(day))


def sell(db, ref, units, on):
    wac_repo.issue(db, LAMP, units, ref, date.fromisoformat(on))


def stock_exceptions(db):
    return {r["exception_key"]: r for r in db.execute(
        "SELECT * FROM ops.exception WHERE type = 'stock_difference' ORDER BY exception_key")}


def lines(out):
    return {sku: st for sku, st in out["statuses"].items()}


@pytest.fixture()
def planned(valued):
    stock_repo.load_backfill(valued, PLAN, by="test")
    return valued


@pytest.fixture()
def four_nights(planned):
    db = planned
    nights = {"2026-11-25": night(db, "2026-11-25"), "2026-11-26": night(db, "2026-11-26"),
              "2026-11-27": night(db, "2026-11-27")}
    # The 3PL tells Shopify the next morning; day 19 issues the lamps dated the day they shipped.
    sell(db, "orders:2026-11-27", 14, "2026-11-27")
    sell(db, "orders:2026-11-28", 9, "2026-11-28")
    nights["2026-11-28"] = night(db, "2026-11-28")
    db.nights = nights
    return db


# ---- schema -----------------------------------------------------------------------------------------

def test_migration_adds_the_reconciliation_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'inventory'")}
    assert {"inventory.stock_snapshot", "inventory.stock_snapshot_line", "inventory.stock_recon",
            "inventory.stock_recon_line", "inventory.stock_count", "inventory.reorder_policy",
            "inventory.lead_time_history", "inventory.demand_week", "inventory.stock_recon_current"} <= tables


# ---- snapshots --------------------------------------------------------------------------------------

def test_a_count_read_twice_is_stored_once(planned):
    levels, now = read("stock_on_hand_2026-11-26.json")
    first = stock_repo.save_snapshot(planned, levels, now, locations=cin7_stock.LOCATIONS)
    again = stock_repo.save_snapshot(planned, list(reversed(levels)), now, locations=cin7_stock.LOCATIONS)
    assert (first["outcome"], again["outcome"]) == ("stored", "replayed")
    assert again["snapshotId"] == first["snapshotId"]
    assert planned.execute("SELECT count(*) AS n FROM inventory.stock_snapshot_line")[0]["n"] == 7


def test_snapshots_and_runs_are_append_only(four_nights):
    for table in ("stock_snapshot_line", "stock_recon_line", "stock_snapshot", "stock_recon"):
        with pytest.raises(DatabaseError, match="append-only"):
            four_nights.execute(f"DELETE FROM inventory.{table}")


# ---- the book at the end of a day ------------------------------------------------------------------

def test_the_book_as_of_a_day_leaves_out_later_movements(planned):
    sell(planned, "orders:2026-11-27", 14, "2026-11-27")
    assert stock_repo.book_as_of(planned, date(2026, 11, 26))[LAMP].on_hand == 95
    assert stock_repo.book_as_of(planned, date(2026, 11, 27))[LAMP].on_hand == 81
    b = stock_repo.book_as_of(planned, date(2026, 11, 26))[LAMP]
    assert b.value_minor == 302029             # day 14's 95 lamps at 31.7925


# ---- the four nights --------------------------------------------------------------------------------

def test_night_one_the_throws_are_pending_not_raised(planned):
    out = night(planned, "2026-11-25")
    fl = out["firstLook"]
    assert lines(fl) == {LAMP: "matched", OAK: "matched", T130: "pending", T150: "matched"}
    assert out["confirm"] is None
    assert stock_exceptions(planned) == {}
    [t130] = [ln for ln in stock_repo._lines(planned, fl["reconId"]) if ln["sku"] == T130]
    assert (t130["counted"], t130["book"], t130["difference"], t130["value"]) == (398, 400, -2, "22.73")


def test_quarantine_is_counted_apart_and_agrees_with_the_damaged_layer(planned):
    fl = night(planned, "2026-11-25")["firstLook"]
    [oak] = [ln for ln in stock_repo._lines(planned, fl["reconId"]) if ln["sku"] == OAK]
    assert (oak["counted"], oak["quarantine"], oak["book"], oak["difference"]) == (237, 3, 237, 0)
    assert fl["quarantine"] == {OAK: {"warehouse": 3, "book": 3}}


def test_night_two_confirms_the_throws_and_raises_one_exception(four_nights):
    out = four_nights.nights["2026-11-26"]
    assert lines(out["confirm"]) == {LAMP: "matched", OAK: "matched", T130: "difference", T150: "matched"}
    exc = stock_exceptions(four_nights)
    e = exc["stock:THROW-LIN-130:2026-11-25"]
    assert (e["owner_role"], e["stage"], e["status"], e["amount_minor"], e["currency"]) == (
        "ops", "inventory", "open", 2273, "USD")
    assert e["title"] == ("THROW-LIN-130: 398 counted by the warehouse, 400 in the books "
                          "(2 short, 22.73 USD at average cost)")
    ev = e["evidence"]
    assert (ev["counted"], ev["book"], ev["difference"], ev["reason"]) == (398, 400, -2, "count_differs")
    assert e["due_at"] is not None              # day 21's SLA clock started


def test_a_transfer_between_locations_is_not_a_difference(four_nights):
    fl = four_nights.nights["2026-11-26"]["firstLook"]
    [oak] = [ln for ln in stock_repo._lines(four_nights, fl["reconId"]) if ln["sku"] == OAK]
    assert oak["byLocation"] == {ELIZ: 100, NEWARK: 137}
    assert (oak["counted"], oak["book"], oak["status"]) == (237, 237, "matched")
    assert fl["byLocation"] == {ELIZ: 100, NEWARK: 137 + 95 + 398 + 203 + 2}


def test_the_mirror_samples_are_a_sku_the_books_dont_know(four_nights):
    assert lines(four_nights.nights["2026-11-26"]["firstLook"])[MIRROR] == "pending"
    assert lines(four_nights.nights["2026-11-27"]["confirm"])[MIRROR] == "unknown_sku"
    e = stock_exceptions(four_nights)["stock:MIR-OAK-80:2026-11-26"]
    assert e["amount_minor"] is None and e["evidence"]["book"] is None
    assert e["evidence"]["reason"] == "unknown_sku"
    assert e["title"] == "MIR-OAK-80: 2 in the warehouse, a SKU the books don't know"


def test_the_black_friday_lamps_were_timing_and_never_raised(four_nights):
    n = four_nights.nights
    assert lines(n["2026-11-27"]["firstLook"])[LAMP] == "pending"           # shelf 81, book still 95
    assert lines(n["2026-11-28"]["confirm"])[LAMP] == "cleared"             # book caught up: 81 = 81
    assert lines(n["2026-11-28"]["firstLook"])[LAMP] == "matched"           # 72 = 72
    assert not any(k.startswith("stock:LAMP") for k in stock_exceptions(four_nights))


def test_a_difference_that_stays_is_one_exception_not_one_a_night(four_nights):
    n = four_nights.nights
    keys = [k for k in stock_exceptions(four_nights) if k.startswith("stock:THROW-LIN-130")]
    assert keys == ["stock:THROW-LIN-130:2026-11-25"]
    ids = {four_nights.execute("""SELECT exception_id FROM inventory.stock_recon_line
                                  WHERE recon_id = :r AND sku = :s""", {"r": n[d]["confirm"]["reconId"], "s": T130}
                               )[0]["exception_id"] for d in ("2026-11-26", "2026-11-27", "2026-11-28")}
    assert len(ids) == 1
    assert sorted(stock_exceptions(four_nights)) == ["stock:MIR-OAK-80:2026-11-26", "stock:THROW-LIN-130:2026-11-25"]


def test_rerunning_a_night_adds_a_run_and_raises_nothing_new(four_nights):
    before = stock_exceptions(four_nights)
    again = stock_repo.nightly(four_nights, date(2026, 11, 28))
    assert stock_exceptions(four_nights).keys() == before.keys()
    current = four_nights.execute("SELECT id FROM inventory.stock_recon_current WHERE business_date = '2026-11-28' "
                                  "AND kind = 'first_look'")[0]["id"]
    assert current == again["firstLook"]["reconId"]


# ---- the recount ------------------------------------------------------------------------------------

def test_the_recount_posts_the_shrink_at_the_average_and_closes_the_exception(four_nights):
    out = stock_repo.record_count(four_nights, T130, 398, date(2026, 11, 30), actor=OPS,
                                  note="Recounted B-02 and the aisle: 398, two short")
    assert (out["difference"], out["value"], out["adjustmentRef"], out["wacAfter"]) == (
        -2, "-22.73", "count:THROW-LIN-130:2026-11-30", "11.3644")
    assert out["exception"] == {"key": "stock:THROW-LIN-130:2026-11-25", "status": "resolved",
                                "resolution": "stock_adjusted"}
    assert wac_repo.position(four_nights, T130).on_hand == 398
    assert wac_repo.position(four_nights, T130).value_minor == 454576 - 2273
    [m] = four_nights.execute("SELECT * FROM inventory.cost_movement WHERE ref = 'count:THROW-LIN-130:2026-11-30'")
    assert (m["kind"], m["units"], m["value_minor"], m["recorded_by"]) == ("adjustment", -2, -2273, "ops-sam")
    assert four_nights.execute("SELECT * FROM inventory.wac_check") == []
    ev = exceptions_repo.events(four_nights, int(stock_exceptions(four_nights)[
        "stock:THROW-LIN-130:2026-11-25"]["id"]))
    assert ev[-1]["action"] == "resolve" and ev[-1]["details"]["adjustment_ref"] == "count:THROW-LIN-130:2026-11-30"


def test_after_the_recount_the_next_night_matches(four_nights):
    stock_repo.record_count(four_nights, T130, 398, date(2026, 11, 30), actor=OPS, note="Recounted B-02: 398")
    levels, _ = read("stock_on_hand_2026-11-28.json")
    stock_repo.save_snapshot(four_nights, levels, datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc),
                             locations=cin7_stock.LOCATIONS)
    out = stock_repo.nightly(four_nights, date(2026, 11, 30))
    assert lines(out["firstLook"])[T130] == "matched"


def test_only_ops_closes_a_stock_difference_and_nothing_moves_first(four_nights):
    with pytest.raises(lifecycle.Refused, match="belongs to ops"):
        stock_repo.record_count(four_nights, T130, 398, date(2026, 11, 30), actor=CLERK, note="counted")
    assert wac_repo.position(four_nights, T130).on_hand == 400
    assert four_nights.execute("SELECT count(*) AS n FROM inventory.stock_count")[0]["n"] == 0


def test_a_recount_that_agrees_dismisses_without_an_adjustment(four_nights):
    # the two throws turned up in the returns cage: the books were right
    four_nights.execute("SELECT 1")
    out = stock_repo.record_count(four_nights, T130, 400, date(2026, 11, 30), actor=OPS,
                                  note="Found 2 in the returns cage; 400")
    assert out["difference"] == 0 and out["adjustmentRef"] is None
    assert out["exception"]["status"] == "dismissed" and out["exception"]["resolution"] == "no_action_needed"
    assert wac_repo.position(four_nights, T130).on_hand == 400


def test_units_found_come_in_at_the_average(four_nights):
    out = stock_repo.record_count(four_nights, T150, 205, date(2026, 11, 30), actor=OPS, note="Two more in B-03")
    assert (out["difference"], out["value"], out["exception"]) == (2, "28.30", None)
    assert wac_repo.position(four_nights, T150).on_hand == 205


def test_shrink_for_the_month(four_nights):
    stock_repo.record_count(four_nights, T130, 398, date(2026, 11, 30), actor=OPS, note="Recounted B-02: 398")
    s = stock_repo.shrink(four_nights, date(2026, 11, 1), date(2026, 11, 30))
    assert (s["lost"], s["found"]) == ("22.73", "0.00")
    [t] = s["bySku"]
    assert (t["sku"], t["units"], t["lost"], t["rate"]) == (T130, -2, "22.73", "0.50")
    assert s["carried"] == "27703.37"          # the book at cost on the 30th, after 23 lamps sold
    assert s["rate"] == "0.08"                 # 22.73 of 27,726.10


# ---- the read API -----------------------------------------------------------------------------------

def test_reconciliation_view_for_a_night(four_nights):
    v = stock_repo.reconciliation(four_nights, date(2026, 11, 26))
    assert v["firstLook"]["summary"]["byLocation"] == {ELIZ: 100, NEWARK: 835}
    # the second look at the 26th's count ran on the night of the 27th
    got = {ln["sku"]: ln for ln in v["confirm"]["lines"]}
    assert {k: ln["status"] for k, ln in got.items()} == {
        LAMP: "matched", MIRROR: "unknown_sku", OAK: "matched", T130: "difference", T150: "matched"}
    assert got[T130]["exception"] == "stock:THROW-LIN-130:2026-11-25"
    assert got[MIRROR]["book"] is None and got[MIRROR]["byLocation"] == {NEWARK: 2}
    classes = {c["sku"]: c["abc"] for c in v["cycleCounts"]["classes"]}
    assert classes == {OAK: "A", LAMP: "A", T130: "B", T150: "C"}
    first = v["cycleCounts"]["plan"][0]
    assert first["week"] == "2026-11-30" and {T130, MIRROR} <= set(first["skus"])
    with pytest.raises(purchasing_repo.NotFound):
        stock_repo.reconciliation(four_nights, date(2026, 11, 20))


# ---- lead times and reorder points ------------------------------------------------------------------

def test_lead_time_is_measured_from_the_po_to_the_last_receipt(four_nights):
    obs = {o.po_number: o for o in stock_repo.observations(four_nights, "FSLY", date(2026, 11, 28))}
    assert obs["PO-1042"].total_days == 84 and obs["PO-1042"].source == "truemargin"
    assert [o.total_days for o in obs.values()] == [95, 109, 88, 93, 84]
    dg = stock_repo.observations(four_nights, "DGBW", date(2026, 11, 28))
    assert [(o.po_number, o.total_days) for o in dg][-1] == ("PO-1043", 83)


def test_day_6_milestones_that_come_after_the_receipt_are_not_used_for_legs(four_nights):
    """Day 6's recorded Terminal49 events for this box are dated after Harborview received it."""
    db = four_nights
    sid = db.execute("SELECT id FROM logistics.shipment WHERE shipment_ref = 'SHP-1042'")[0]["id"]
    cid = db.execute("""INSERT INTO logistics.container (shipment_id, container_number, container_type)
                        VALUES (:s, 'ONEU7039187', '40HC') RETURNING id""", {"s": sid})[0]["id"]
    for code, name in (("vessel_loaded", "03_vessel_loaded"), ("vessel_discharged", "10_vessel_discharged"),
                       ("full_out", "14_full_out")):
        ts = load_json(f"terminal49/webhooks/{name}.json")
        at = next(i["attributes"]["timestamp"] for i in ts["included"] if i["type"] == "transport_event")
        t = datetime.fromisoformat(at)
        db.execute("""INSERT INTO logistics.milestone_event (container_id, source, source_event_id, code, occurred_at,
                      utc_offset_min) VALUES (:c, 'terminal49', :id, :code, :at, :off)""",
                   {"c": cid, "id": name, "code": code, "at": t, "off": int(t.utcoffset().total_seconds() // 60)})
    o = next(o for o in stock_repo.observations(db, "FSLY", date(2026, 11, 28)) if o.po_number == "PO-1042")
    assert (o.loaded_on, o.discharged_on, o.out_on) == (date(2026, 11, 3), date(2026, 12, 4), date(2026, 12, 10))
    assert o.legs is None and o.legs_problem == "milestone dates disagree with the order and receipt dates"
    assert o.total_days == 84
    view = stock_repo.reorder_view(db, LAMP, date(2026, 11, 28))
    assert any("legs not used for PO-1042" in n for n in view["notes"])
    assert view["leadTime"]["legsFrom"] == 4


def test_lamp_reorder_point_from_the_containers_not_the_quote(four_nights):
    v = stock_repo.reorder_view(four_nights, LAMP, date(2026, 11, 28))
    assert v["leadTime"]["measured"] == {"n": 5, "mean": "93.8", "sd": "9.5", "min": 84, "max": 109}
    assert (v["leadTime"]["quotedDays"], v["leadTime"]["gapDays"], v["leadTime"]["laterThanQuoted"]) == (
        75, "18.8", "5 of 5")
    assert v["demand"]["perWeek"] == "11.62" and v["demand"]["source"] == "backfill"
    assert v["reorderPoint"] == {"leadDays": "93.8", "leadSdDays": "9.5", "z": "1.6449",
                                 "demandDuringLead": "155.6", "safetyStock": 31, "reorderPoint": 187}
    assert v["ifQuoted"]["reorderPoint"] == 139
    assert v["position"] == {"onHand": 72, "onOrder": [], "total": 72, "daysOfCover": "43.4"}
    assert v["suggestion"]["orderNow"] is True and v["suggestion"]["quantity"] == 165


def test_oak_is_fine_by_the_quote_and_short_by_the_containers(four_nights):
    v = stock_repo.reorder_view(four_nights, OAK, date(2026, 11, 28))
    assert (v["position"]["total"], v["ifQuoted"]["reorderPoint"], v["reorderPoint"]["reorderPoint"]) == (237, 198, 268)
    assert v["byQuote"]["orderNow"] is False
    assert v["suggestion"] == {"orderNow": True, "quantity": 100, "orderUpTo": 336, "shortBy": 99,
                               "roundedFor": "moq", "moq": 100, "unitsPerCarton": 1, "reviewDays": 28}


def test_po_1044_counts_as_on_order_once_it_is_placed(four_nights):
    purchasing_repo.create(four_nights, purchasing.from_json(load_json("example/po_1044.json")))
    v = stock_repo.reorder_view(four_nights, OAK, date(2026, 12, 1))
    assert v["position"]["onOrder"] == [{"poNumber": "PO-1044", "orderedOn": "2026-11-30", "units": 60}]
    assert v["position"]["total"] == 297 and v["suggestion"]["orderNow"] is False
    assert stock_repo.reorder_view(four_nights, OAK, date(2026, 11, 29))["position"]["onOrder"] == []


def test_stockout_weeks_are_not_demand(four_nights):
    v = stock_repo.reorder_view(four_nights, T150, date(2026, 11, 28))
    assert v["demand"]["weeksUsed"] == 10 and v["demand"]["perWeek"] == "12.00"
    assert v["demand"]["weeksLeftOut"] == ["2026-09-28", "2026-10-05", "2026-10-12"]
    assert v["reorderPoint"]["reorderPoint"] == 172 and v["suggestion"]["orderNow"] is False


def test_lumpy_throws_are_flagged(four_nights):
    v = stock_repo.reorder_view(four_nights, T130, date(2026, 11, 28))
    assert v["demand"]["lumpy"] is True and v["demand"]["spikes"] == ["2026-09-21", "2026-11-02"]
    assert v["leadTime"]["measured"]["mean"] == "84.8" and v["reorderPoint"]["reorderPoint"] == 447
    assert any(n.startswith("lumpy demand") for n in v["notes"])


def test_shopify_weeks_replace_the_backfill(four_nights):
    db = four_nights
    db.execute("""INSERT INTO sales.shop_order (order_id, shop_domain, name, created_at, currency, event_id, payload_hash)
                  VALUES ('9001', 'oakline.myshopify.com', '#9001', '2026-11-17T15:00:00Z', 'USD', 'evt-9001', :h)""",
               {"h": "a" * 64})
    db.execute("""INSERT INTO sales.shop_order_line (order_id, line_id, sku, quantity, unit_price_minor)
                  VALUES ('9001', '1', :s, 40, 8900)""", {"s": LAMP})
    wk, source = stock_repo.weeks(db, LAMP, date(2026, 11, 28))
    assert wk[-1].start == date(2026, 11, 16) and wk[-1].units == 40
    assert source == "backfill+shopify"
