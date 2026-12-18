"""Day 21 on a real Postgres: the running example's checks become exceptions, people act on them,
and the inbox API serves them by role."""
import json
from datetime import datetime, timezone

import pytest

from db import exceptions_repo, items_repo, packing_repo, posting_repo, shipments_repo
from db.executor import DatabaseError
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import save
from tests.db.test_receiving import run_poll
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_matching import billed, match, pass1, pass1_receipt  # noqa: F401  (fixtures)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from tests.db.test_tracking import HBL, FakeSfn, deliver, fixture_route, tracked  # noqa: F401  (fixture)
from tests.support.fake_embeddings import HashingEmbedder
from truemargin import posting
from truemargin.exceptions import lifecycle, taxonomy

pytest.importorskip("psycopg")

UTC = timezone.utc
RAISED = datetime(2026, 10, 7, 14, 0, tzinfo=UTC)       # Wednesday 10:00 in New York
FRIDAY = datetime(2026, 10, 9, 15, 0, tzinfo=UTC)       # Friday 11:00
BUYER = lifecycle.Actor("user:mei", "person", ("buyer",))
CONTROLLER = lifecycle.Actor("user:ruth", "person", ("controller",))


@pytest.fixture()
def example(seeded):
    """Shipment 1042 with both invoices and both packing lists stored and cross-checked."""
    shipments_repo.create(seeded, shipments_repo.from_json(load_json("example/booking_shp_1042.json")))
    docs = [save(seeded, n)[0] for n in ("ci_fsly_260918", "pl_fsly_260918", "ci_dgbw_bw261107", "pl_dgbw_bw261107")]
    packing_repo.refresh(seeded, docs)
    return seeded


def match_items(db):
    """Day 4: run the SKU matcher over the stored invoices, as the item-match Lambda would."""
    for doc in db.execute("SELECT document_id FROM docs.commercial_invoice ORDER BY document_id"):
        items_repo.match_document(db, HashingEmbedder(), doc["document_id"])


def by_type(db, now=FRIDAY):
    return {v["type"]: v for v in exceptions_repo.list_inbox(db, now=now)}


def test_the_running_example_raises_four_exceptions_with_owners(example):
    out = exceptions_repo.sync_from_checks(example, now=RAISED)
    assert len(out["created"]) == 4
    inbox = exceptions_repo.list_inbox(example, now=FRIDAY)
    assert [(v["type"], v["owner"], v["title"]) for v in inbox] == [
        ("invoice_vs_packing_list", "buyer", "PO-1042: billed is not what was packed"),
        ("packing_list_errors", "ops", "LY-PL-260918: the packing list contradicts itself"),
        ("packing_list_errors", "ops", "BW2026-1107-PL: the packing list contradicts itself"),
        ("booking_vs_load", "ops", "SHP-1042: the booking does not fit the cargo"),
    ]


def test_the_lamps_cost_110_dollars_and_point_at_both_documents(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    lamps = by_type(example)["invoice_vs_packing_list"]
    assert (lamps["amountMinor"], lamps["currency"], lamps["supplier"], lamps["shipment"]) == \
        (11000, "USD", "FSLY", "SHP-1042")
    row = exceptions_repo.get(example, lamps["id"])
    check = row["evidence"]["checks"][0]
    assert check["code"] == "invoiced_vs_packed"
    assert check["invoice_document_id"] and check["packing_list_document_id"]


def test_one_booking_email_settles_both_differences_so_they_are_one_exception(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    booking = exceptions_repo.get(example, by_type(example)["booking_vs_load"]["id"])
    assert [c["code"] for c in booking["evidence"]["checks"]] == ["booked_packages_differ", "booked_volume_differs"]


def test_warnings_that_ask_nothing_stay_on_the_document(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    codes = {c["code"] for v in exceptions_repo.list_inbox(example)
             for c in exceptions_repo.get(example, v["id"])["evidence"]["checks"]}
    assert "low_confidence" not in codes and "named_place_differs" not in codes


def test_syncing_again_raises_nothing_new(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    again = exceptions_repo.sync_from_checks(example, now=FRIDAY)
    assert again["created"] == [] and len(again["existing"]) == 4
    assert example.execute("SELECT count(*) AS n FROM ops.exception")[0]["n"] == 4


def test_age_and_sla_are_in_business_hours(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    lamps = by_type(example)["invoice_vs_packing_list"]
    assert (lamps["age"], lamps["breached"], lamps["escalatedTo"]) == ("2d 1h", True, "controller")
    summary = exceptions_repo.aging_summary(example, now=FRIDAY)
    assert summary["open"] == 4 and summary["byOwner"]["ops"]["open"] == 3


# Day 11's running example has damage, but nothing lost in transit and nothing unannounced.
# Days 6 and 7 come from day 6's recorded journey, in the test after this one.
# Day 12's six come from its own match, in the test after that. The every-type test covers the rest.
DAY_6 = {"tracking_failed", "milestone_overdue", "demurrage_incurred", "detention_incurred", "shipment_delayed"}
DAY_12 = {t.code for t in taxonomy.TYPES if t.day == 12}
DAY_14 = {t.code for t in taxonomy.TYPES if t.code.startswith("inventory.")}   # stock valuation raises its own
NOT_IN_THE_RUNNING_EXAMPLE = {"receiving_short_in_transit", "receiving_not_on_asn", "unclassified",
                              "sales_refused", "entry_summary_unreadable", "freight_bill_unreadable",
                              "instruction_in_document"} | DAY_6 | DAY_12 | DAY_14


def test_every_type_from_day_2_to_day_20_appears_with_an_owner_and_an_age(example):
    match_items(example)
    run_poll(example, "poll_2026-11-24.json")
    posting_repo.raise_exception(example, posting.Event("evt-landed-1042", "ShipmentLanded", {"po_number": "PO-1042"}),
                                 "no rule for this event")
    # the database stamped those two with today's date; put them on Wednesday with the rest
    example.execute("UPDATE ops.exception SET raised_at = :r", {"r": RAISED})
    exceptions_repo.sync_from_checks(example, now=RAISED)
    planned = load_json("example/exceptions_planned.json")["exceptions"]
    exceptions_repo.seed(example, planned, now=RAISED)
    inbox = exceptions_repo.list_inbox(example, now=FRIDAY)
    types = {v["type"] for v in inbox}
    assert types == {t.code for t in taxonomy.TYPES} - NOT_IN_THE_RUNNING_EXAMPLE
    assert all(v["owner"] in taxonomy.ROLES and v["ageSeconds"] > 0 for v in inbox)
    bank = next(v for v in inbox if v["type"] == "vendor_bank_change")
    assert bank["owner"] == "controller" and inbox.index(bank) < 5


def test_day_6_and_7_flags_join_the_inbox_owned_by_ops(tracked):
    """Day 6 raises its flags into ops.exception with owner 'logistics', which no person signs in as.
    The table keeps them under ops, and the next sync sets the stage, the due time and the history."""
    from db import tracking_repo, tracking_service
    from integrations.http import Recorded
    from integrations.terminal49.client import Terminal49
    from truemargin.logistics.milestones import Milestone
    import lambdas.container_flow.handler as flow

    db, c = tracked
    seq = load_json("terminal49/webhooks/sequence.json")
    sfn = FakeSfn()
    from tests.db.test_delays import FakeEvents, deliver as deliver_with_events
    events = FakeEvents()
    for name in seq["received_in_order"][:10] + seq["eta_updates"]:      # day 7: the ETA slips 4 days
        deliver_with_events(db, name, events)
    for name in seq["received_in_order"][10:] + [seq["lfd"]]:
        deliver(db, sfn, name)
    flow.handler({"action": "close_out", "containerId": c.id}, db=db, sfn=sfn)
    tracking_service.overdue(db, c.id, Milestone.LOADED, 86400)
    hbl_tr = load_json("terminal49/api/tracking_request_hbl_failed.json")["data"]
    tracking_repo.save_tracking_request(db, "SHP-1042", provider_id=hbl_tr["id"], request_type="bill_of_lading",
                                       request_number=HBL, scac="ONEY", status="pending")
    tracking_service.poll(db, Terminal49("test-key", Recorded(fixture_route)))
    raised = db.execute("SELECT type, owner_role, evidence->>'raised_owner' AS raised FROM ops.exception")
    assert {r["type"] for r in raised} == DAY_6
    assert {(r["owner_role"], r["raised"]) for r in raised} == {("ops", "logistics")}

    db.execute("UPDATE ops.exception SET raised_at = :r", {"r": RAISED})
    out = exceptions_repo.sync_from_checks(db, now=RAISED)
    assert len(out["adopted"]) == 5
    inbox = exceptions_repo.list_inbox(db, now=FRIDAY, roles=("ops",))
    assert {v["type"] for v in inbox} == DAY_6
    assert {(v["owner"], v["shipment"]) for v in inbox} == {("ops", "SHP-1042")}
    assert {r["stage"] for r in db.execute("SELECT stage FROM ops.exception")} == {"logistics"}
    demurrage = next(v for v in inbox if v["type"] == "demurrage_incurred")
    ops = lifecycle.Actor("user:dev", "person", ("ops",))
    exceptions_repo.act(db, demurrage["id"], lifecycle.Event(
        "resolve", note="accrued, matched on the terminal invoice", resolution="accepted_variance",
        details={"amount_minor": 30000, "currency": "USD"}), ops, now=FRIDAY)
    assert exceptions_repo.get(db, demurrage["id"])["status"] == "resolved"


def test_day_12_match_exceptions_close_and_reopen_with_a_reason(pass1):
    """Day 12 raises "match.quantity_short" for the AP clerk and closes it itself when a recount finds the
    lamps. The table fills in how it was closed, and empties it again when the variance comes back."""
    from dataclasses import replace as dc_replace
    from db import receiving_repo
    from truemargin.receiving.receipt import Count

    db = pass1
    match(db, "PO-1042")
    db.execute("UPDATE ops.exception SET raised_at = :r", {"r": RAISED})
    out = exceptions_repo.sync_from_checks(db, now=RAISED)
    short = by_type(db)["match.quantity_short"]
    assert short["id"] in out["adopted"]
    assert (short["owner"], short["po"], short["amountMinor"]) == ("ap_clerk", "PO-1042", 11000)

    first = pass1_receipt()
    receiving_repo.save_receipt(db, dc_replace(first, counts=first.counts + (Count("LAMP-CER-SAGE", 5, "A-05", "",
                                                                                   "LY-LP-2210"),)))
    match(db, "PO-1042")
    row = exceptions_repo.get(db, short["id"])
    assert (row["status"], row["resolution"], row["resolved_by"]) == ("resolved", "cleared_by_rematch", "system:match")
    assert "match.quantity_short" not in by_type(db)

    receiving_repo.save_receipt(db, first)
    match(db, "PO-1042")
    row = exceptions_repo.get(db, short["id"])
    assert (row["status"], row["resolution"], row["resolved_at"]) == ("open", None, None)


def test_first_time_supplier_codes_are_one_exception_each_until_a_person_confirms(example):
    match_items(example)
    exceptions_repo.sync_from_checks(example, now=RAISED)
    skus = [v for v in exceptions_repo.list_inbox(example, now=FRIDAY) if v["type"] == "sku_match_needed"]
    assert sorted(v["title"].split(":")[0] for v in skus) == ["BW-TH-13017", "BW-TH-15020", "LY-LP-2210", "LY-ST-0458"]
    assert {(v["owner"], v["supplier"]) for v in skus} >= {("ops", "FSLY"), ("ops", "DGBW")}
    lamp = next(v for v in skus if v["title"].startswith("LY-LP-2210"))
    assert lamp["po"] == "PO-1042"
    detail = exceptions_repo.get(example, lamp["id"])
    assert any("LAMP-CER-SAGE" in c["message"] for c in detail["evidence"]["checks"])

    # The person confirms the mapping in the item API (day 4). The next sync says so on the exception,
    # and the owner closes it with the SKU.
    items_repo.confirm(example, items_repo.Confirmation("FSLY", "LY-LP-2210", "LAMP-CER-SAGE", "EA", 1,
                                                        "arn:aws:iam::111122223333:user/ops-reviewer", None))
    out = exceptions_repo.sync_from_checks(example, now=FRIDAY)
    assert lamp["id"] in out["cleared"] and out["created"] == []
    ops = lifecycle.Actor("user:dev", "person", ("ops",))
    exceptions_repo.act(example, lamp["id"], lifecycle.Event("resolve", note="confirmed in the item API",
                                                             resolution="mapping_confirmed",
                                                             details={"sku": "LAMP-CER-SAGE"}), ops, now=FRIDAY)
    assert exceptions_repo.get(example, lamp["id"])["status"] == "resolved"


def test_a_sale_day_19_could_not_record_goes_to_the_controller(example):
    from db import sales_repo
    sales_repo.raise_exception(example, "sales:order-1001:stock", "Order 1001: selling 96, 95 on hand",
                               {"order": "1001"}, shipment_ref="SHP-1042")
    out = exceptions_repo.sync_from_checks(example, now=RAISED)
    v = by_type(example)["sales_refused"]
    assert v["id"] in out["adopted"] and (v["owner"], v["shipment"]) == ("controller", "SHP-1042")


def test_exceptions_days_11_and_17_raise_themselves_join_the_inbox(example):
    run_poll(example, "poll_2026-11-24.json")
    damage = by_type(example)["receiving_damaged"]
    assert (damage["owner"], damage["po"], damage["amountMinor"], damage["breached"]) == ("ops", "PO-1042", 14550, False)
    assert damage["dueAt"]  # from the type's SLA until the next sync stores it

    out = exceptions_repo.sync_from_checks(example, now=RAISED)
    assert damage["id"] in out["adopted"]
    assert [e["action"] for e in exceptions_repo.events(example, damage["id"])] == ["raise"]
    assert exceptions_repo.get(example, damage["id"])["due_at"] is not None
    assert exceptions_repo.sync_from_checks(example, now=RAISED)["adopted"] == []

    ops = lifecycle.Actor("user:dev", "person", ("ops",))
    exceptions_repo.act(example, damage["id"], lifecycle.Event(
        "resolve", note="3 side tables, photos on the delivery receipt", resolution="debit_note",
        details={"debit_note_ref": "DN-FSLY-0007", "amount_minor": 14550, "currency": "USD"}), ops, now=FRIDAY)
    assert exceptions_repo.get(example, damage["id"])["status"] == "resolved"


def test_a_document_the_pipeline_gave_up_on_is_an_exception(example):
    doc = example.execute("""INSERT INTO docs.document (sha256, s3_bucket, s3_key, file_name, size_bytes, status, error)
                             VALUES (repeat('a', 64), 'inbox', 'uploads/x.pdf', 'scan-0117.pdf', 10, 'needs_review',
                                     'no blueprint matched this document') RETURNING id""")[0]["id"]
    exceptions_repo.sync_from_checks(example, now=RAISED)
    v = by_type(example)["document_unreadable"]
    assert v["title"] == "scan-0117.pdf: a value on a document could not be read" and v["owner"] == "buyer"
    assert exceptions_repo.get(example, v["id"])["document_id"] == doc


def test_the_owner_resolves_and_history_keeps_every_step(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    ex_id = by_type(example)["invoice_vs_packing_list"]["id"]
    exceptions_repo.act(example, ex_id, lifecycle.Event("wait", note="asked Lianyi for the carton count",
                                                        waiting_on="supplier"), BUYER, now=RAISED)
    exceptions_repo.act(example, ex_id, lifecycle.Event("resume", note="19 cartons confirmed"), BUYER, now=FRIDAY)
    exceptions_repo.act(example, ex_id, lifecycle.Event(
        "resolve", note="5 lamps not shipped, claimed", resolution="debit_note",
        details={"debit_note_ref": "DN-1042-01", "amount_minor": 11000, "currency": "USD"}), BUYER, now=FRIDAY)
    row = exceptions_repo.get(example, ex_id)
    assert (row["status"], row["resolution"], row["resolved_by"]) == ("resolved", "debit_note", "user:mei")
    assert [e["action"] for e in exceptions_repo.events(example, ex_id)] == ["raise", "wait", "resume", "resolve"]
    assert exceptions_repo.list_inbox(example, now=FRIDAY, roles=("buyer",)) == []


def test_a_refused_event_changes_nothing(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    ex_id = by_type(example)["invoice_vs_packing_list"]["id"]
    ops = lifecycle.Actor("user:dan", "person", ("ops",))
    with pytest.raises(lifecycle.Refused):
        exceptions_repo.act(example, ex_id, lifecycle.Event("dismiss", note="x", resolution="duplicate",
                                                            details={"duplicate_of": "1"}), ops, now=FRIDAY)
    assert exceptions_repo.get(example, ex_id)["status"] == "open"
    assert len(exceptions_repo.events(example, ex_id)) == 1


def test_the_history_cannot_be_edited(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    with pytest.raises(DatabaseError, match="append-only"):
        example.execute("UPDATE ops.exception_event SET note = 'nothing happened'")
    with pytest.raises(DatabaseError, match="append-only"):
        example.execute("DELETE FROM ops.exception_event")
    with pytest.raises(DatabaseError, match="append-only"):
        example.execute("TRUNCATE ops.exception_event")


def test_the_database_refuses_a_closed_exception_without_a_resolution(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    with pytest.raises(DatabaseError):
        example.execute("UPDATE ops.exception SET status = 'resolved'")


def test_a_fixed_document_is_flagged_for_closing_not_closed(example):
    exceptions_repo.sync_from_checks(example, now=RAISED)
    example.execute("DELETE FROM docs.cross_check WHERE scope = 'shipment'")
    out = exceptions_repo.sync_from_checks(example, now=FRIDAY)
    exceptions_repo.sync_from_checks(example, now=FRIDAY)
    booking = by_type(example)["booking_vs_load"]
    assert out["cleared"] == [booking["id"]] and booking["status"] == "open"
    notes = [e["note"] for e in exceptions_repo.events(example, booking["id"]) if e["action"] == "comment"]
    assert notes == ["The check that raised this no longer fires. Confirm and close it."]


# ---- the API, with the claims the Cognito authorizer passes ------------------------------------

@pytest.fixture()
def api(example, monkeypatch):
    import lambdas.exceptions_api.handler as h
    monkeypatch.setattr(h, "_db", example)
    exceptions_repo.sync_from_checks(example, now=RAISED)

    def call(route, groups, *, path=None, body=None, query=None):
        claims = {"sub": "abc-123", "username": "mei", "cognito:groups": groups}
        out = h.handler({"routeKey": route, "pathParameters": path, "queryStringParameters": query,
                         "body": json.dumps(body) if body is not None else None,
                         "requestContext": {"authorizer": {"jwt": {"claims": claims}}}})
        return out["statusCode"], json.loads(out["body"])
    return call


def test_api_lists_what_your_roles_own(api):
    status, body = api("GET /exceptions", "[ops]")
    assert status == 200 and {i["owner"] for i in body["items"]} == {"ops"} and body["count"] == 3
    _, everyone = api("GET /exceptions", "[ops]", query={"all": "1"})
    assert everyone["count"] == 4


def test_api_reads_groups_as_a_list_or_as_the_http_api_string(api):
    assert api("GET /me", ["buyer", "controller"])[1]["roles"] == ["buyer", "controller"]
    assert api("GET /me", "[buyer controller]")[1]["roles"] == ["buyer", "controller"]


def test_api_without_a_role_is_refused(api):
    assert api("GET /exceptions", "[]")[0] == 403
    assert api("GET /exceptions", "[admins]")[0] == 403


def test_api_detail_has_evidence_history_and_what_resolved_means(api):
    _, items = api("GET /exceptions", "[buyer]")
    status, d = api("GET /exceptions/{id}", "[buyer]", path={"id": str(items["items"][0]["id"])})
    assert status == 200 and d["canAct"]
    assert d["typeInfo"]["resolvedMeans"].startswith("The difference is claimed")
    assert d["events"][0]["action"] == "raise" and d["evidence"]["checks"][0]["code"] == "invoiced_vs_packed"


def test_api_acts_and_refuses_with_the_right_status(api):
    _, items = api("GET /exceptions", "[buyer]")
    ex = str(items["items"][0]["id"])
    status, err = api("POST /exceptions/{id}/events", "[ops]", path={"id": ex},
                      body={"action": "resolve", "resolution": "debit_note", "note": "x"})
    assert status == 403 and "belongs to buyer" in err["errors"][0]
    status, err = api("POST /exceptions/{id}/events", "[buyer]", path={"id": ex},
                      body={"action": "resolve", "resolution": "debit_note", "note": "x"})
    assert status == 422 and "needs debit_note_ref" in err["errors"][0]
    status, v = api("POST /exceptions/{id}/events", "[buyer]", path={"id": ex},
                    body={"action": "resolve", "resolution": "debit_note", "note": "claimed",
                          "details": {"debit_note_ref": "DN-1042-01", "amount_minor": 11000, "currency": "USD"}})
    assert status == 200 and v["status"] == "resolved"
    status, _ = api("POST /exceptions/{id}/events", "[buyer]", path={"id": ex},
                    body={"action": "resolve", "resolution": "debit_note", "note": "again"})
    assert status == 409


def test_api_rejects_bad_input(api):
    assert api("GET /exceptions/{id}", "[buyer]", path={"id": "1 OR 1=1"})[0] == 400
    assert api("GET /exceptions/{id}", "[buyer]", path={"id": "999"})[0] == 404
    assert api("POST /exceptions/{id}/events", "[buyer]", path={"id": "1"}, body=["x"])[0] == 400


def test_api_types_lists_the_taxonomy(api):
    _, body = api("GET /exception-types", "[ops]")
    assert len(body["types"]) == len(taxonomy.TYPES)
    bank = next(t for t in body["types"] if t["code"] == "vendor_bank_change")
    assert bank["owner"] == "controller" and bank["resolutions"][0]["needs"] == [
        "called_number_source", "confirmed_by", "call_time"]


def test_aging_lambda_raises_new_exceptions_and_publishes_metrics(example, monkeypatch):
    import lambdas.exception_aging.handler as h

    class CW:
        def __init__(self):
            self.calls = []

        def put_metric_data(self, **kw):
            self.calls.append(kw)

    cw = CW()
    monkeypatch.setattr(h, "_db", example)
    monkeypatch.setattr(h, "_cw", cw)
    out = h.handler({})
    assert out["raised"] == 4 and out["open"] == 4
    data = cw.calls[0]["MetricData"]
    assert cw.calls[0]["Namespace"] == "TrueMargin/Exceptions"
    assert {(d["MetricName"], tuple(x["Value"] for x in d.get("Dimensions", []))) for d in data} >= {
        ("Open", ()), ("Breached", ()), ("OldestBusinessHours", ()), ("Open", ("ops",)), ("Open", ("buyer",))}
    assert h.handler({})["raised"] == 0
