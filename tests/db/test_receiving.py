"""Day 11 on a real Postgres: receipts from recorded Cin7 polls, stored once, checked against the ASN."""
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from db import receiving_repo, shipments_repo
from db.executor import DatabaseError
from integrations.cin7 import client as c7
from integrations.cin7 import poll
from integrations.cin7.client import Cin7Client, Credentials
from integrations.cin7.receipts import parse_advanced_purchase
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import save
from tests.support.replay import ReplayTransport
from truemargin.receiving.receipt import Count

pytest.importorskip("psycopg")

CREDS = Credentials("acct-0f3c9a", "k3y-that-must-never-be-logged")
TASK_1 = "3f9a6d10-2411-4c7e-8b21-0a5d1c242411"
TASK_2 = "3f9a6d10-2511-4c7e-8b21-0a5d1c252511"


@pytest.fixture()
def asn_ready(seeded):
    """Both POs, the booking, and both packing lists (the ASN) stored as on day 3."""
    shipments_repo.create(seeded, shipments_repo.from_json(load_json("example/booking_shp_1042.json")))
    for name in ("pl_fsly_260918", "pl_dgbw_bw261107"):
        save(seeded, name)
    return seeded


class Sleeps:
    def __init__(self):
        self.t, self.slept = 0.0, []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def run_poll(db, name):
    rec = load_json(f"cin7/{name}")
    tr = ReplayTransport(rec, c7.BASE_URL, required_headers=("api-auth-accountid", "api-auth-applicationkey"))
    t = Sleeps()
    out = poll.poll(db, Cin7Client(CREDS, tr, clock=t.clock, sleep=t.sleep), datetime.fromisoformat(rec["now"]))
    assert tr.done, "the poll did not make every recorded call"
    return out, t.slept


def receipts(db):
    return db.execute("""SELECT external_task_id, version, is_current, times_seen, po_number, received_on::text AS d,
                                shipment_id IS NOT NULL AS linked
                         FROM inventory.receipt ORDER BY id""")


# ---- schema ---------------------------------------------------------------------------------------

def test_migration_adds_the_day_11_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables "
        "WHERE table_schema IN ('inventory', 'ops')")}
    assert {"inventory.receipt", "inventory.receipt_line", "inventory.received_by_sku",
            "inventory.receiving_finding", "inventory.sync_cursor", "ops.exception"} <= tables


def test_accepted_is_computed_and_damage_cannot_exceed_what_arrived(asn_ready):
    r = parse_advanced_purchase(load_json("cin7/poll_2026-11-24.json")["exchanges"][1]["response"]["body"]).receipts[0]
    saved = receiving_repo.save_receipt(asn_ready, r)
    rows = asn_ready.execute("""SELECT sku, received_quantity, damaged_quantity, accepted_quantity, sku_id IS NOT NULL AS known
                                FROM inventory.receipt_line WHERE receipt_id = :r ORDER BY sku""", {"r": saved.receipt_id})
    assert rows == [{"sku": "LAMP-CER-SAGE", "received_quantity": 95, "damaged_quantity": 0, "accepted_quantity": 95,
                     "known": True},
                    {"sku": "OAK-SIDE-NAT", "received_quantity": 240, "damaged_quantity": 3, "accepted_quantity": 237,
                     "known": True}]
    with pytest.raises(DatabaseError):
        asn_ready.execute("UPDATE inventory.receipt_line SET damaged_quantity = 241 WHERE sku = 'OAK-SIDE-NAT'")
    with pytest.raises(Exception, match="generated column"):
        asn_ready.execute("UPDATE inventory.receipt_line SET accepted_quantity = 240")


def test_only_one_current_version_per_warehouse_receipt(asn_ready):
    r = parse_advanced_purchase(load_json("cin7/poll_2026-11-24.json")["exchanges"][1]["response"]["body"]).receipts[0]
    receiving_repo.save_receipt(asn_ready, r)
    with pytest.raises(DatabaseError) as e:
        asn_ready.execute("""
            INSERT INTO inventory.receipt (source, external_task_id, version, content_hash, po_number, received_on, counts)
            VALUES ('cin7', :t, 2, repeat('a', 64), 'PO-1042', '2026-11-24', '[]')""", {"t": TASK_1})
    assert e.value.kind == "unique"


# ---- the two recorded polls ------------------------------------------------------------------------------

def test_poll_1_stores_pass_1_skips_the_draft_and_ignores_a_po_we_dont_know(asn_ready):
    out, slept = run_poll(asn_ready, "poll_2026-11-24.json")
    assert out["since"] == "2026-11-17T22:00:00+00:00" and slept == []
    assert out["purchases"] == 3 and out["ignored"] == ["PO-0988"] and out["drafts"] == [TASK_2]
    assert out["receipts"] == [{"taskId": TASK_1, "poNumber": "PO-1042", "version": 1, "outcome": "new"}]
    assert out["closed"] == ["PO-1042"]
    assert out["shipments"] == {"SHP-1042": ["short_packed:LAMP-CER-SAGE", "damaged:OAK-SIDE-NAT"]}
    assert out["exceptionsRaised"] == ["receiving:SHP-1042:PO-1042:OAK-SIDE-NAT:damaged"]
    assert receipts(asn_ready) == [{"external_task_id": TASK_1, "version": 1, "is_current": True, "times_seen": 1,
                                    "po_number": "PO-1042", "d": "2026-11-24", "linked": True}]
    status = asn_ready.execute("SELECT po_number, status FROM purchasing.purchase_order ORDER BY po_number")
    assert status == [{"po_number": "PO-1042", "status": "received"}, {"po_number": "PO-1043", "status": "issued"}]


def test_poll_2_waits_out_a_429_and_stores_the_repost_once(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    out, slept = run_poll(asn_ready, "poll_2026-11-25.json")
    assert slept == [60.0]
    assert out["since"] == "2026-11-24T21:45:00+00:00"           # 15 minutes of overlap with poll 1
    assert out["receipts"] == [{"taskId": TASK_1, "poNumber": "PO-1042", "version": 1, "outcome": "duplicate"},
                               {"taskId": TASK_2, "poNumber": "PO-1043", "version": 1, "outcome": "new"}]
    assert [(r["external_task_id"], r["version"], r["times_seen"]) for r in receipts(asn_ready)] == [
        (TASK_1, 1, 2), (TASK_2, 1, 1)]
    seen = asn_ready.execute("SELECT external_updated_at::text AS u FROM inventory.receipt WHERE external_task_id = :t",
                             {"t": TASK_1})
    assert seen == [{"u": "2026-11-25 09:31:55+00"}]
    assert out["shipments"]["SHP-1042"] == ["short_packed:LAMP-CER-SAGE", "damaged:OAK-SIDE-NAT",
                                            "over:THROW-LIN-150"]
    assert out["exceptionsRaised"] == []                           # the damage was raised by poll 1, once


def test_running_poll_2_again_changes_nothing_but_the_sightings(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    run_poll(asn_ready, "poll_2026-11-25.json")
    before = asn_ready.execute("SELECT count(*) AS n FROM inventory.receipt_line")
    rec = load_json("cin7/poll_2026-11-25.json")
    rec["exchanges"] = rec["exchanges"][1:]                       # no 429 this time
    for ex in rec["exchanges"][:1]:
        ex["request"]["query"]["UpdatedSince"] = "2026-11-25T21:45:00"
    tr = ReplayTransport(rec, c7.BASE_URL)
    out = poll.poll(asn_ready, Cin7Client(CREDS, tr, sleep=lambda s: None),
                    datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc))
    assert [r["outcome"] for r in out["receipts"]] == ["duplicate", "duplicate"]
    assert asn_ready.execute("SELECT count(*) AS n FROM inventory.receipt_line") == before
    assert asn_ready.execute("SELECT count(*) AS n FROM ops.exception") == [{"n": 1}]


def test_the_view_adds_up_current_receipts(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    run_poll(asn_ready, "poll_2026-11-25.json")
    rows = asn_ready.execute("SELECT po_number, sku, received, damaged, accepted, receipts FROM inventory.received_by_sku "
                             "ORDER BY po_number, sku")
    assert [(r["sku"], r["received"], r["damaged"], r["accepted"], r["receipts"]) for r in rows] == [
        ("LAMP-CER-SAGE", 95, 0, 95, 1), ("OAK-SIDE-NAT", 240, 3, 237, 1),
        ("THROW-LIN-130", 400, 0, 400, 1), ("THROW-LIN-150", 203, 0, 203, 1)]


def test_findings_carry_the_money_at_the_po_price(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    run_poll(asn_ready, "poll_2026-11-25.json")
    rows = receiving_repo.findings(asn_ready, "SHP-1042")
    assert [(r["code"], r["sku"], r["quantity"], r["percent_bp"], r["amount_minor"], r["currency"], r["owner_role"])
            for r in rows] == [
        ("short_packed", "LAMP-CER-SAGE", 5, 500, 11000, "USD", "ap_clerk"),
        ("damaged", "OAK-SIDE-NAT", 3, 125, 14550, "USD", "ops"),
        ("over", "THROW-LIN-150", 3, 150, 25650, "CNY", "ap_clerk")]


def test_the_damage_exception_has_an_owner_and_its_evidence(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    exc = asn_ready.execute("""SELECT exception_key, type, stage, status, owner_role, title, supplier_code, po_number,
                                      shipment_ref, amount_minor, currency, raised_by, evidence
                               FROM ops.exception""")
    assert len(exc) == 1
    e = exc[0]
    evidence = e.pop("evidence")
    evidence = evidence if isinstance(evidence, dict) else json.loads(evidence)
    assert e == {"exception_key": "receiving:SHP-1042:PO-1042:OAK-SIDE-NAT:damaged", "type": "receiving_damaged",
                 "stage": "receiving", "status": "open", "owner_role": "ops",
                 "title": "3 OAK-SIDE-NAT damaged on receipt, SHP-1042 (145.50 USD)", "supplier_code": "FSLY",
                 "po_number": "PO-1042", "shipment_ref": "SHP-1042", "amount_minor": 14550, "currency": "USD",
                 "raised_by": "receiving-check"}
    assert evidence["sku_row"] == {"poNumber": "PO-1042", "sku": "OAK-SIDE-NAT", "itemCode": "LY-ST-0458",
                                   "stated": 240, "packed": 240, "received": 240, "damaged": 3, "accepted": 237,
                                   "status": "closed"}
    assert [r["taskId"] for r in evidence["receipts"]] == [TASK_1]


def test_a_closed_exception_is_not_reopened_or_rewritten(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    asn_ready.execute("UPDATE ops.exception SET status = 'resolved', title = 'claimed with the insurer', "
                      "resolved_at = now(), resolution = 'debit_note'")  # day 21: closed means a resolution
    _, raised = receiving_repo.refresh(asn_ready, "SHP-1042")
    assert raised == []
    assert asn_ready.execute("SELECT status, title FROM ops.exception") == [
        {"status": "resolved", "title": "claimed with the insurer"}]


# ---- a corrected receipt is a new version ------------------------------------------------------------------

def test_a_changed_repost_is_a_new_version_and_the_check_follows_it(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    first = parse_advanced_purchase(load_json("cin7/poll_2026-11-24.json")["exchanges"][1]["response"]["body"]).receipts[0]
    # The warehouse recounts: one more table goes to quarantine.
    fixed = replace(first, counts=(Count("OAK-SIDE-NAT", 236, "A-01", "", "LY-ST-0458"),
                                   Count("OAK-SIDE-NAT", 4, "QUARANTINE", "", "LY-ST-0458"),
                                   Count("LAMP-CER-SAGE", 95, "A-04", "", "LY-LP-2210")))
    saved = receiving_repo.save_receipt(asn_ready, fixed)
    assert (saved.version, saved.outcome) == (2, "changed")
    rows = asn_ready.execute("""SELECT version, is_current, superseded_by IS NOT NULL AS superseded
                                FROM inventory.receipt ORDER BY version""")
    assert rows == [{"version": 1, "is_current": False, "superseded": True},
                    {"version": 2, "is_current": True, "superseded": False}]
    rep, raised = receiving_repo.refresh(asn_ready, "SHP-1042")
    assert raised == []                                     # same exception, updated in place
    assert asn_ready.execute("SELECT amount_minor FROM ops.exception") == [{"amount_minor": 19400}]
    # and posting the first count again is version 3, not a silent return to version 1
    assert receiving_repo.save_receipt(asn_ready, first).version == 3


def test_a_receipt_for_a_po_we_never_issued_is_stored_but_linked_to_nothing(asn_ready):
    r = parse_advanced_purchase(load_json("cin7/poll_2026-11-24.json")["exchanges"][1]["response"]["body"]).receipts[0]
    receiving_repo.save_receipt(asn_ready, replace(r, po_number="PO-0988", task_id="other"))
    row = asn_ready.execute("SELECT purchase_order_id, shipment_id FROM inventory.receipt")[0]
    assert row == {"purchase_order_id": None, "shipment_id": None}


def test_without_a_packing_list_the_po_is_the_notice(seeded):
    shipments_repo.create(seeded, shipments_repo.from_json(load_json("example/booking_shp_1042.json")))
    lines = receiving_repo.asn_for_po(seeded, "PO-1042")
    assert [(ln.sku, ln.stated, ln.packed) for ln in lines] == [("OAK-SIDE-NAT", 240, 240), ("LAMP-CER-SAGE", 100, 100)]


def test_the_cursor_only_moves_when_a_poll_finishes(asn_ready):
    rec = load_json("cin7/poll_2026-11-24.json")
    rec["exchanges"][1]["response"] = {"status": 500, "headers": {}, "body": "boom"}
    tr = ReplayTransport({"exchanges": [rec["exchanges"][0]] + [rec["exchanges"][1]] * 3}, c7.BASE_URL)
    with pytest.raises(c7.Cin7Error):
        poll.poll(asn_ready, Cin7Client(CREDS, tr, sleep=lambda s: None, max_retries=2),
                  datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc))
    assert receiving_repo.get_cursor(asn_ready, "cin7", "purchases") is None
    run_poll(asn_ready, "poll_2026-11-24.json")
    assert receiving_repo.get_cursor(asn_ready, "cin7", "purchases") == datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)


def test_poll_time_must_carry_a_timezone(asn_ready):
    with pytest.raises(ValueError):
        poll.poll(asn_ready, Cin7Client(CREDS, ReplayTransport({"exchanges": []}, c7.BASE_URL)),
                  datetime(2026, 11, 24, 22, 0))


# ---- the Lambdas ---------------------------------------------------------------------------------------------

@pytest.fixture()
def poll_lambda(asn_ready, monkeypatch):
    import boto3
    from botocore.stub import Stubber
    import lambdas.cin7_poll.handler as h
    sm = boto3.client("secretsmanager", region_name="us-east-1")
    stub = Stubber(sm)
    monkeypatch.setattr(h, "_db", asn_ready)
    monkeypatch.setattr(h, "_secrets", sm)
    monkeypatch.setenv("CIN7_SECRET_ARN", "arn:aws:secretsmanager:us-east-1:111122223333:secret:truemargin/cin7-core")
    with stub:
        yield h, stub


def _secret(stub, value):
    stub.add_response("get_secret_value", {"SecretString": json.dumps(value)},
                      {"SecretId": "arn:aws:secretsmanager:us-east-1:111122223333:secret:truemargin/cin7-core"})


def test_poll_lambda_does_nothing_until_the_secret_is_filled_in(poll_lambda):
    h, stub = poll_lambda
    _secret(stub, {"account_id": "REPLACE_ME", "application_key": "generated"})
    assert h.handler({"source": "schedule"}) == {"status": "not_configured"}


def test_poll_lambda_runs_a_poll_and_never_logs_the_key(poll_lambda, caplog):
    import logging
    h, stub = poll_lambda
    _secret(stub, {"account_id": "acct-0f3c9a", "application_key": "k3y-that-must-never-be-logged"})
    rec = load_json("cin7/poll_2026-11-24.json")
    tr = ReplayTransport(rec, c7.BASE_URL, required_headers=("api-auth-applicationkey",))
    caplog.set_level(logging.INFO)
    out = h.handler({"source": "schedule"}, client=Cin7Client(CREDS, tr),
                    now=datetime.fromisoformat(rec["now"]))
    assert out["status"] == "ok" and out["receipts"][0]["outcome"] == "new"
    assert "acct-0f3c9a" in caplog.text and "k3y-that-must-never-be-logged" not in caplog.text


def test_receiving_api_shows_what_arrived_against_what_was_announced(asn_ready, monkeypatch):
    import lambdas.receiving_api.handler as h
    monkeypatch.setattr(h, "_db", asn_ready)
    run_poll(asn_ready, "poll_2026-11-24.json")
    run_poll(asn_ready, "poll_2026-11-25.json")
    res = h.handler({"routeKey": "GET /receiving/{shipmentRef}", "pathParameters": {"shipmentRef": "shp-1042"}})
    assert res["statusCode"] == 200
    body = json.loads(res["body"])
    assert [(s["sku"], s["stated"], s["packed"], s["received"], s["damaged"], s["accepted"]) for s in body["skus"]] == [
        ("LAMP-CER-SAGE", 100, 95, 95, 0, 95), ("OAK-SIDE-NAT", 240, 240, 240, 3, 237),
        ("THROW-LIN-130", 400, 400, 400, 0, 400), ("THROW-LIN-150", 200, 200, 203, 0, 203)]
    assert [f["code"] for f in body["findings"]] == ["short_packed", "damaged", "over"]
    assert [(r["taskId"], r["timesSeen"]) for r in body["receipts"]] == [(TASK_1, 2), (TASK_2, 1)]
    missing = h.handler({"routeKey": "GET /receiving/{shipmentRef}", "pathParameters": {"shipmentRef": "SHP-9999"}})
    assert missing["statusCode"] == 404
    assert h.handler({"routeKey": "POST /receiving"})["statusCode"] == 404
