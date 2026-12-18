"""Day 8 on a real Postgres: SHP-1042 classified, priced at departure for its entry date, and the
broker's 7501 read, checked, compared and announced for the books."""
import json
from datetime import date
from decimal import Decimal

import pytest

from db import duty_repo, fx_repo
from integrations.frankfurter.client import Rate
from integrations.http import Recorded
from integrations.usitc.client import HtsClient, Line
from tests.conftest import load_json
from tests.db.test_delays import FakeEvents
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import booked, register  # noqa: F401  (fixture)
from tests.db.test_tracking import tracked  # noqa: F401  (fixture)
from tests.support.duty_book import ACTIONS, RATES
from tests.unit.test_duty import usitc_route
from truemargin import bda

pytest.importorskip("psycopg")

BROKER = "arn:aws:sts::123456789012:assumed-role/ops/kamran"
MAPPED = {"LY-ST-0458": "OAK-SIDE-NAT", "LY-LP-2210": "LAMP-CER-SAGE", "BW-TH-13017": "THROW-LIN-130",
          "BW-TH-15020": "THROW-LIN-150"}
HTS = {"OAK-SIDE-NAT": "9403.60.8081", "LAMP-CER-SAGE": "9405.21.6000", "THROW-LIN-130": "6301.90.0030",
       "THROW-LIN-150": "6301.90.0030"}
DEPARTED = date(2026, 10, 28)


def map_all(db):
    for code, sku in MAPPED.items():
        db.execute("""INSERT INTO master.sku_mapping (supplier_item_id, sku_id, supplier_uom, base_per_uom,
                                                       confirmed_by, evidence)
                      SELECT i.id, k.id, 'EA', 1, :by, '{"basis": "manual"}'
                      FROM master.supplier_item i, master.sku k WHERE i.code = :c AND k.sku = :s""",
                   {"c": code, "s": sku, "by": BROKER})


def store_rates(db):
    lines = [Line(r.htsno, f"Example: {r.description}", r.general, r.htsno[:10], ("No.",)) for r in RATES]
    duty_repo.store_lines(db, lines, effective_from=date(2026, 1, 1), retrieved_on=date(2026, 1, 5))
    for a in ACTIONS:
        duty_repo.store_action(db, a, source="example configuration")
    fx_repo.store(db, [Rate(date(2026, 10, 27), "USD", "CNY", Decimal("7.16"))])


@pytest.fixture()
def priced(tracked):
    db, _ = tracked
    map_all(db)
    for sku, h in HTS.items():
        duty_repo.classify(db, sku, h, by=BROKER, basis="broker's advice, example")
    store_rates(db)
    return db


def save_7501(db, **changes):
    doc = register(db, "es_shp_1042" + json.dumps(changes, sort_keys=True))
    result = load_json("bda/es_shp_1042.result.json")
    for path, value in changes.items():
        node = result["inference_result"]
        *head, leaf = path.split(".")
        for part in head:
            node = node[int(part)] if part.isdigit() else node[part]
        node[leaf] = value
    return doc, duty_repo.save_entry_summary_extraction(db, doc, bda.normalize(result))


def exceptions(db):
    return db.execute("SELECT exception_key, type, stage, owner_role, amount_minor, raised_by FROM ops.exception "
                      "WHERE type = 'duty_vs_estimate' ORDER BY exception_key")


# ---- classification and rates --------------------------------------------------------------

def test_migration_adds_the_day_8_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables "
        "WHERE table_schema IN ('master', 'logistics')")}
    assert {"master.sku_classification", "master.hts_rate", "master.tariff_action",
            "logistics.duty_estimate", "logistics.entry_summary"} <= tables


def test_a_classification_keeps_who_and_why(seeded):
    duty_repo.classify(seeded, "LAMP-CER-SAGE", "9405.21.6000", by=BROKER, basis="CBP ruling N312345 (example)")
    [row] = seeded.execute("""SELECT k.hts_code, c.classified_by, c.basis FROM master.sku k
                              JOIN master.sku_classification c ON c.sku_id = k.id WHERE k.sku = 'LAMP-CER-SAGE'""")
    assert (row["hts_code"], row["classified_by"]) == ("9405.21.6000", BROKER)
    for bad in (dict(htsno="9405.21", by=BROKER, basis="x"), dict(htsno="9405.21.6000", by="kamran", basis="x"),
                dict(htsno="9405.21.6000", by=BROKER, basis=" ")):
        with pytest.raises(duty_repo.Invalid):
            duty_repo.classify(seeded, "LAMP-CER-SAGE", bad["htsno"], by=bad["by"], basis=bad["basis"])
    with pytest.raises(duty_repo.NotFound):
        duty_repo.classify(seeded, "NOPE", "9405.21.6000", by=BROKER, basis="x")
    with pytest.raises(Exception, match="sku_hts_code_format"):
        seeded.execute("UPDATE master.sku SET hts_code = '9405.21' WHERE sku = 'LAMP-CER-SAGE'")


def test_a_revised_rate_closes_the_old_one_the_day_before(seeded):
    client = HtsClient(Recorded(usitc_route))
    first = duty_repo.store_lines(seeded, [client.line("9405.21.6000")], effective_from=date(2026, 1, 1),
                                  retrieved_on=date(2026, 1, 5))
    again = duty_repo.store_lines(seeded, [client.line("9405.21.6000")], effective_from=date(2026, 3, 1),
                                  retrieved_on=date(2026, 3, 1))
    revised = Line("9405.21.6000", "lamps", "6%", "9405.21.60", ("No.",))
    changed = duty_repo.store_lines(seeded, [revised], effective_from=date(2026, 7, 1), retrieved_on=date(2026, 7, 3))
    assert (first.added, again.unchanged, changed.changed) == (["9405.21.6000"], ["9405.21.6000"], ["9405.21.6000"])
    book = duty_repo.rate_book(seeded)
    assert book.general("9405.21.6000", date(2026, 6, 30)).general == "3.9%"
    assert book.general("9405.21.6000", date(2026, 7, 1)).general == "6%"
    with pytest.raises(duty_repo.Invalid, match="already stored"):
        duty_repo.store_lines(seeded, [Line("9405.21.6000", "lamps", "7%", "", ())],
                              effective_from=date(2026, 7, 1), retrieved_on=date(2026, 7, 4))


def test_the_weekly_sync_refreshes_the_numbers_we_use(priced):
    import lambdas.hts_sync.handler as h
    out = h.handler({}, db=priced, client=HtsClient(Recorded(usitc_route)), today=date(2026, 11, 2))
    assert out == {"numbers": 3, "added": [], "changed": [], "unchanged": 3, "failed": {}}


# ---- the estimate --------------------------------------------------------------------------

def test_shp_1042_departure_estimate_is_priced_for_its_entry_date(priced):
    saved = duty_repo.estimate_shipment(priced, "SHP-1042", estimated_on=DEPARTED, reason="departure")
    est = saved.estimate
    assert (saved.version, est.entry_date, est.complete) == (1, date(2026, 11, 28), True)   # the B/L's ETA
    assert str(est.total.as_decimal()) == "4568.26"
    assert [(ln.sku, str(ln.duty.as_decimal())) for ln in est.lines] == [
        ("OAK-SIDE-NAT", "2910.00"), ("LAMP-CER-SAGE", "635.80"), ("THROW-LIN-130", "569.86"),
        ("THROW-LIN-150", "358.20")]
    view = duty_repo.duty_view(priced, "SHP-1042")
    assert view["estimate"]["entryDateBasis"] == "eta" and view["estimate"]["fx"] == {"CNY": "7.16"}


def test_with_no_eta_the_entry_date_is_departure_plus_the_crossing(booked):
    assert duty_repo.expected_entry_date(booked, "SHP-1042") == (date(2026, 12, 2), "etd_plus_transit")


def test_one_departure_estimate_per_shipment(priced):
    import lambdas.duty_estimate.handler as h
    ev = {"detail": {"shipmentRef": "SHP-1042", "containerNumber": "ONEU7039187", "milestone": "vessel_departed",
                     "at": "2026-10-28T06:10:00Z", "implied": False}}
    first, second = h.handler(ev, db=priced), h.handler(ev, db=priced)
    assert first["estimated"] and first["total"] == "4568.26" and first["problems"] == []
    assert second == {"shipmentRef": "SHP-1042", "estimated": False, "reason": "departure estimate already made"}
    assert h.handler({"detail": {"shipmentRef": "SHP-9999", "at": "2026-10-28T06:10:00Z"}}, db=priced)["skipped"]
    with pytest.raises(Exception, match="duty_estimate_one_departure"):
        priced.execute("""INSERT INTO logistics.duty_estimate (shipment_id, version, reason, estimated_on, entry_date,
                                                                detail, entered_minor, duty_minor, mpf_minor, hmf_minor,
                                                                complete)
                          SELECT shipment_id, 9, 'departure', estimated_on, entry_date, detail, 0, 0, 0, 0, true
                          FROM logistics.duty_estimate LIMIT 1""")


def test_an_unclassified_sku_and_a_factory_hs_code_that_differs(priced):
    priced.execute("UPDATE master.sku SET hts_code = NULL WHERE sku = 'THROW-LIN-150'")
    from tests.db.test_packing import save
    save(priced, "ci_fsly_260918")
    priced.execute("UPDATE docs.commercial_invoice_line SET hs_code = '9403.70' WHERE item_code = 'LY-ST-0458'")
    est = duty_repo.estimate_shipment(priced, "SHP-1042", estimated_on=DEPARTED).estimate
    assert sorted(p.code for p in est.problems) == ["invoice_hs_differs", "not_classified"]
    assert not est.complete


def test_the_api_classifies_prices_and_shows(priced):
    import lambdas.duty_api.handler as h
    ctx = {"authorizer": {"iam": {"userArn": BROKER}}}
    r = h.handler({"routeKey": "PUT /skus/{sku}/hts", "pathParameters": {"sku": "lamp-cer-sage"}, "requestContext": ctx,
                   "body": json.dumps({"htsno": "9405.21.6000", "basis": "re-checked with the broker"})}, db=priced)
    assert r["statusCode"] == 200 and json.loads(r["body"])["classifiedBy"] == BROKER
    r = h.handler({"routeKey": "PUT /skus/{sku}/hts", "pathParameters": {"sku": "LAMP-CER-SAGE"},
                   "body": json.dumps({"htsno": "9405.21.6000", "basis": "x", "classifiedBy": BROKER})}, db=priced)
    assert r["statusCode"] == 403
    r = h.handler({"routeKey": "POST /shipments/{shipmentRef}/duty-estimates",
                   "pathParameters": {"shipmentRef": "shp-1042"}, "body": json.dumps({"entryDate": "2026-12-02"})},
                  db=priced, today=DEPARTED)
    assert r["statusCode"] == 201 and json.loads(r["body"])["total"] == "4568.26"
    assert h.handler({"routeKey": "POST /shipments/{shipmentRef}/duty-estimates",
                      "pathParameters": {"shipmentRef": "SHP-1042"}, "body": '{"entryDate": "2/12/26"}'},
                     db=priced)["statusCode"] == 400
    assert h.handler({"routeKey": "POST /shipments/{shipmentRef}/duty-estimates",
                      "pathParameters": {"shipmentRef": "SHP-1042"}, "body": '{"entryDate": "2027-12-02"}'},
                     db=priced, today=DEPARTED)["statusCode"] == 400     # no FY2028 fee table
    r = h.handler({"routeKey": "GET /shipments/{shipmentRef}/duty", "pathParameters": {"shipmentRef": "SHP-1042"}},
                  db=priced)
    assert json.loads(r["body"])["estimate"]["version"] == 1
    assert h.handler({"routeKey": "GET /shipments/{shipmentRef}/duty", "pathParameters": {"shipmentRef": "SHP-9"}},
                     db=priced)["statusCode"] == 404


# ---- the entry summary ---------------------------------------------------------------------

def test_the_7501_is_compared_and_every_difference_goes_to_the_controller(priced):
    duty_repo.estimate_shipment(priced, "SHP-1042", estimated_on=DEPARTED, reason="departure")
    doc, out = save_7501(priced)
    assert (out["status"], out["entryNumber"], out["shipmentRef"], out["differences"]) == (
        "extracted", "XYZ-0421042-6", "SHP-1042", 3)
    assert [(e["exception_key"], e["owner_role"], e["amount_minor"]) for e in exceptions(priced)] == [
        ("duty:XYZ-0421042-6:6301.90.0030:value", "controller", 104),
        ("duty:XYZ-0421042-6:entry:hmf", "controller", 1),
        ("duty:XYZ-0421042-6:entry:mpf", "controller", 3)]
    assert {e["raised_by"] for e in exceptions(priced)} == {"duty"}
    [event] = out["events"]
    assert (event["Source"], event["DetailType"]) == ("truemargin", "Entry Summary Filed")
    assert event["Detail"] == {"event_id": "7501:XYZ-0421042-6", "shipment_ref": "SHP-1042",
                               "entry_number": "XYZ-0421042-6", "filed_on": "2026-12-04",
                               "duty": "4474.90", "mpf": "69.40", "hmf": "25.04"}   # filer XYZ is no vendor of ours
    assert duty_repo.broker_code(priced, "KCB-2611274") == "KCB"       # Keystone's filer code: its bills are paid as KCB
    assert duty_repo.broker_code(priced, "XYZ-0421042-6") is None
    view = duty_repo.duty_view(priced, "SHP-1042")
    assert view["entries"][0]["comparison"]["difference"] == "1.08"


def test_a_7501_read_twice_raises_nothing_twice(priced):
    duty_repo.estimate_shipment(priced, "SHP-1042", estimated_on=DEPARTED)
    doc, _ = save_7501(priced)
    again = duty_repo.save_entry_summary_extraction(
        priced, doc, bda.normalize(load_json("bda/es_shp_1042.result.json")))
    assert again["exceptionsRaised"] == [] and len(exceptions(priced)) == 3
    _, other = save_7501(priced, reference_number="SHP-1042 copy")
    assert other["status"] == "needs_review" and "duplicate_entry_number" in other["checks"]


def test_a_7501_that_does_not_add_up_is_not_announced(priced):
    duty_repo.estimate_shipment(priced, "SHP-1042", estimated_on=DEPARTED)
    _, out = save_7501(priced, total="4569.43")
    assert out["status"] == "needs_review" and "total_mismatch" in out["checks"] and "events" not in out


def test_a_7501_for_no_known_shipment(priced):
    _, out = save_7501(priced, bl_number="MAEU000000000", reference_number="")
    assert out["status"] == "needs_review" and "shipment_not_found" in out["checks"]
    assert priced.execute("SELECT count(*) AS n FROM logistics.entry_summary")[0]["n"] == 0


def test_a_7501_with_no_estimate_still_goes_to_the_controller(priced):
    _, out = save_7501(priced)
    assert out["differences"] is None and out["exceptionsRaised"] == ["duty:XYZ-0421042-6:entry:no_estimate"]
    assert "events" in out


def test_doc_normalize_publishes_the_savers_events_and_returns_the_rest(priced):
    from lambdas.doc_normalize.handler import publish
    duty_repo.estimate_shipment(priced, "SHP-1042", estimated_on=DEPARTED)
    _, out = save_7501(priced)
    events = FakeEvents()
    publish(out.pop("events"), client=events)
    [entry] = events.put
    assert entry["Source"] == "truemargin" and json.loads(entry["Detail"])["event_id"] == "7501:XYZ-0421042-6"
    assert "events" not in out

    class Refused(FakeEvents):
        def put_events(self, Entries):
            return {"FailedEntryCount": 1, "Entries": [{"ErrorCode": "x"}]}
    with pytest.raises(RuntimeError):
        publish([{"Source": "truemargin", "DetailType": "Entry Summary Filed", "Detail": {}}], client=Refused())
