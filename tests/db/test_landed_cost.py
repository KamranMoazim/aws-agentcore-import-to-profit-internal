"""Day 10 on a real Postgres: SHP-1042's landed cost, from the departure estimate to final.

Builds on day 9's accrued shipment, then adds what arrives in real life: the packing lists, the
forwarder's two bills and the broker's 7501. Each event that changes a cost is fed through the
landed-cost Lambda exactly as EventBridge would deliver it."""
import json
from decimal import Decimal

import pytest

from db import costing_repo
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_duty import priced, save_7501  # noqa: F401  (fixture)
from tests.db.test_freight import accrual, accrued, closed_out, journeyed, loaded_event, save_bill  # noqa: F401
from tests.db.test_delays import FakeEvents
from tests.db.test_packing import booked, save  # noqa: F401  (fixture)
from tests.db.test_tracking import tracked  # noqa: F401  (fixture)

pytest.importorskip("psycopg")

REF = "SHP-1042"


def on_bus(entry):
    """An event as the bus hands it to a rule's target."""
    d = entry["Detail"]
    return {"source": entry.get("Source", "truemargin"), "detail-type": entry["DetailType"],
            "detail": d if isinstance(d, dict) else json.loads(d)}


def landed(db, entry):
    import lambdas.landed_cost.handler as h
    return h.handler(on_bus(entry), db=db)


def api(db, route, **params):
    import lambdas.landed_cost_api.handler as h
    query = params.pop("query", None)
    r = h.handler({"routeKey": route, "pathParameters": params, "queryStringParameters": query}, db=db)
    return r["statusCode"], json.loads(r["body"])


def packed(db):
    save(db, "pl_fsly_260918")
    save(db, "pl_dgbw_bw261107")


def per_unit(view):
    return {k["sku"]: Decimal(k["perUnit"]) for k in view["skus"]}


def test_migration_adds_the_day_10_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'costing'")}
    assert tables == {"costing.landed_cost_run", "costing.landed_cost_allocation", "costing.landed_cost_unit"}


def test_the_costs_accrued_event_makes_the_first_estimate(journeyed):
    db, _ = journeyed
    events = FakeEvents()
    accrual(db, loaded_event(), events)
    costs = next(e for e in events.put if e["DetailType"] == "Costs Accrued")
    out = landed(db, costs)
    assert out["version"] == 1 and out["basis"] == "estimate" and out["changed"] is True
    assert out["total"] == "28795.41"                    # 20,027.15 goods + 4,200 freight + duty and fees
    # no packing list yet: everything that goes by volume went by value, and it says so
    assert any("spread by value, not volume" in n for n in out["notes"])
    # the same event again, a retry: no new version
    assert landed(db, costs) == {"shipmentRef": REF, "version": 1, "basis": "estimate", "changed": False}


def test_free_time_accrued_at_close_out_recosts_the_shipment(journeyed):
    db, c = journeyed
    accrual(db, loaded_event())
    out = accrual(db, closed_out(db, c))
    assert out["landedCost"] == {"version": 1, "basis": "estimate", "changed": True}
    view = costing_repo.shipment_view(db, REF)
    assert view["total"] == "29345.41"
    assert view["reason"] == "free time accrued"
    assert (view["freight"], view["notOnBooks"]) == ("4750.00", "550.00")   # demurrage + detention, not booked yet


def test_the_packing_lists_move_the_freight_to_the_tables(accrued):
    db, _, _ = accrued
    before = per_unit(costing_repo.shipment_view(db, REF))
    packed(db)
    code, out = api(db, "POST /shipments/{shipmentRef}/landed-cost", shipmentRef=REF)
    assert code == 201 and out["version"] == 2 and out["notes"] == []
    after = per_unit(costing_repo.shipment_view(db, REF))
    # same total, different shares: by volume the tables carry 87% of the freight, by value 58%
    assert out["total"] == "29345.41"
    assert after["OAK-SIDE-NAT"] - before["OAK-SIDE-NAT"] == Decimal("5.4439")
    assert after["THROW-LIN-130"] < before["THROW-LIN-130"]
    assert after == {"OAK-SIDE-NAT": Decimal("77.6148"), "LAMP-CER-SAGE": Decimal("32.1530"),
                     "THROW-LIN-130": Decimal("11.4916"), "THROW-LIN-150": Decimal("14.5296")}
    code, again = api(db, "POST /shipments/{shipmentRef}/landed-cost", shipmentRef=REF)
    assert code == 200 and again["changed"] is False and again["version"] == 2


def test_the_7501_and_the_two_bills_make_it_final(accrued):
    db, _, _ = accrued
    packed(db)
    costing_repo.run(db, REF, reason="packing lists")
    # in the order they arrive: the 7501 on Dec 4, the freight bill on Dec 28, the demurrage bill on Jan 8
    _, filed = save_7501(db)
    [ev] = filed["events"]
    r = landed(db, ev)
    assert (r["version"], r["basis"], r["total"]) == (3, "estimate", "29346.49")    # freight is still accrued
    _, out = save_bill(db)
    r = landed(db, out["events"][0])
    assert (r["version"], r["basis"], r["total"]) == (4, "estimate", "29631.49")    # free time still accrued
    _, out = save_bill(db, "fwd_bwf_0009")
    r = landed(db, out["events"][0])
    assert (r["version"], r["basis"], r["total"]) == (5, "final", "29756.49")
    view = costing_repo.shipment_view(db, REF)
    assert (view["freight"], view["duty"], view["fees"], view["notOnBooks"]) == ("5160.00", "4474.90", "94.44",
                                                                                   "0.00")
    assert per_unit(view) == {"OAK-SIDE-NAT": Decimal("79.0962"), "LAMP-CER-SAGE": Decimal("32.4304"),
                              "THROW-LIN-130": Decimal("11.5319"), "THROW-LIN-150": Decimal("14.5880")}
    # every cost's share of every line is kept, and the shares add up to the run
    allocations = view["allocations"]
    assert sum(Decimal(a["amount"]) for a in allocations) == Decimal("29756.49")
    duty = {a["sku"]: a["amount"] for a in allocations if a["code"] == "duty"}
    assert duty == {"OAK-SIDE-NAT": "2910.00", "LAMP-CER-SAGE": "635.80", "THROW-LIN-130": "570.46",
                    "THROW-LIN-150": "358.64"}                # the 7501 enters both throws on one line
    assert {a["state"] for a in allocations if a["kind"] != "goods"} == {"actual"}


def test_older_versions_stay_readable_and_a_sku_shows_its_history(accrued):
    db, _, _ = accrued
    packed(db)
    costing_repo.run(db, REF, reason="packing lists")
    code, v1 = api(db, "GET /shipments/{shipmentRef}/landed-cost", shipmentRef=REF, query={"version": "1"})
    assert code == 200 and v1["version"] == 1 and [v["version"] for v in v1["versions"]] == [2, 1]
    code, latest = api(db, "GET /shipments/{shipmentRef}/landed-cost", shipmentRef=REF)
    assert latest["version"] == 2
    code, h = api(db, "GET /skus/{sku}/landed-cost", sku="oak-side-nat")
    assert code == 200 and [(x["version"], x["perUnit"]) for x in h["history"]] == [
        (2, "77.6148"), (1, "72.1709")]
    assert api(db, "GET /shipments/{shipmentRef}/landed-cost", shipmentRef=REF, query={"version": "two"})[0] == 400
    assert api(db, "GET /shipments/{shipmentRef}/landed-cost", shipmentRef=REF, query={"version": "9"})[0] == 404
    assert api(db, "GET /shipments/{shipmentRef}/landed-cost", shipmentRef="SHP-0000")[0] == 404


def test_the_database_keeps_a_run_whole(accrued):
    db, _, _ = accrued
    run = db.execute("SELECT id FROM costing.landed_cost_run ORDER BY id DESC LIMIT 1")[0]
    with pytest.raises(Exception):
        db.execute("UPDATE costing.landed_cost_run SET total_minor = total_minor + 1 WHERE id = :i", {"i": run["id"]})
    with pytest.raises(Exception):
        db.execute("INSERT INTO costing.landed_cost_run (shipment_id, version, basis, reason, inputs_hash) "
                   "SELECT shipment_id, version, basis, reason, inputs_hash FROM costing.landed_cost_run "
                   "WHERE id = :i", {"i": run["id"]})


def test_a_yuan_po_with_no_rate_waits(accrued, monkeypatch):
    db, _, _ = accrued
    # published rates can't be deleted; this is the ECB not having published one yet
    monkeypatch.setattr(costing_repo.fx_repo, "rate_on", lambda *a, **k: None)
    code, out = api(db, "POST /shipments/{shipmentRef}/landed-cost", shipmentRef=REF)
    assert code == 409 and "CNY" in out["errors"][0]
    r = landed(db, {"DetailType": "Freight Billed", "Detail": {"shipment_ref": REF}})
    assert r["shipmentRef"] == REF and "CNY" in r["waiting"]


def test_events_the_landed_cost_does_not_take(accrued):
    db, _, _ = accrued
    assert "skipped" in landed(db, {"DetailType": "Loaded On Board", "Detail": {"shipment_ref": REF}})
    assert "skipped" in landed(db, {"DetailType": "Freight Billed", "Detail": {}})
    assert "skipped" in landed(db, {"DetailType": "Freight Billed", "Detail": {"shipment_ref": "SHP-0000"}})
