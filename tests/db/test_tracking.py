"""Day 6 on a real Postgres: SHP-1042's container from booking to empty return.

Every webhook is fed through the webhook Lambda's handler, signed like Terminal49 signs it, in
the order the fixtures "arrive" (a duplicate departure, the discharge before the arrival).
Step Functions is a fake that records the task tokens it gets back.
"""
import json
from datetime import date, datetime, timezone

import pytest

from db import tracking_repo, tracking_service
from integrations.http import Recorded
from integrations.terminal49 import webhooks
from integrations.terminal49.client import Terminal49
from tests.conftest import FIXTURES, load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.unit.test_terminal49 import fixture_route
from truemargin.logistics.milestones import Milestone

pytest.importorskip("psycopg")

T49 = FIXTURES / "terminal49"
SECRET = {"api_key": "test-key", "webhook_secret": "whsec-test-only"}
MBL, HBL, BOX = "ONEYSZXF07316500", "BWFNYC2611087", "ONEU7039187"


class FakeSfn:
    class TaskTimedOut(Exception):
        pass

    class InvalidToken(Exception):
        pass

    class ExecutionAlreadyExists(Exception):
        pass

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.started: list[str] = []
        self.exceptions = self

    def send_task_success(self, taskToken, output):
        self.sent.append((taskToken, json.loads(output)))

    def start_execution(self, stateMachineArn, name, input):
        if name in self.started:
            raise self.ExecutionAlreadyExists(name)
        self.started.append(name)


def hook_event(name: str, secret: str = SECRET["webhook_secret"]) -> dict:
    raw = (T49 / "webhooks" / name).read_bytes()
    return {"routeKey": "POST /webhooks/terminal49", "body": raw.decode(), "isBase64Encoded": False,
            "headers": {"content-type": "application/json", "x-t49-webhook-signature": webhooks.sign(secret, raw)}}


def deliver(db, sfn, name, secret=SECRET["webhook_secret"]):
    import lambdas.t49_webhook.handler as h
    r = h.handler(hook_event(name, secret), db=db, sfn=sfn, secret=SECRET,
                  client=Terminal49("test-key", Recorded(fixture_route)))
    return r["statusCode"], json.loads(r["body"])


@pytest.fixture()
def tracked(booked):
    db = booked
    tracking_repo.record_bills(db, "SHP-1042", carrier_scac="ONEY", mbl=MBL, hbl=HBL, vessel="MERIDIAN HARMONY",
                               voyage="071E", isf_filed_at=datetime(2026, 10, 30, 2, 0, tzinfo=timezone.utc),
                               eta=datetime.fromisoformat("2026-11-28T08:00:00-05:00"))
    tr = load_json("terminal49/api/tracking_request_mbl_pending.json")["data"]
    tracking_repo.save_tracking_request(db, "SHP-1042", provider_id=tr["id"], request_type="bill_of_lading",
                                       request_number=MBL, scac="ONEY", status="pending")
    c = tracking_repo.add_container(db, "SHP-1042", BOX, seal_number="bwf2610817")
    return db, c


def test_migration_adds_the_day_6_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'logistics'")}
    assert {"logistics.container", "logistics.milestone_event", "logistics.tracking_request",
            "logistics.milestone_wait", "logistics.eta_change", "logistics.tracking_flag"} <= tables


def test_a_house_bill_alone_is_stored_but_not_tracked(booked):
    assert tracking_repo.record_bills(booked, "SHP-1042", carrier_scac="ONEY", mbl=None, hbl=HBL) is None
    s = tracking_repo.shipment(booked, "SHP-1042")
    assert (s["hbl_number"], s["mbl_number"]) == (HBL, None)
    req = tracking_repo.record_bills(booked, "SHP-1042", carrier_scac="ONEY", mbl=MBL, hbl=HBL)
    assert req.request_number == MBL


def test_the_database_refuses_master_equal_to_house_and_bad_container_numbers(booked):
    with pytest.raises(tracking_repo.Invalid):
        tracking_repo.record_bills(booked, "SHP-1042", carrier_scac="ONEY", mbl=MBL, hbl=MBL)
    with pytest.raises(tracking_repo.Invalid) as e:
        tracking_repo.add_container(booked, "SHP-1042", "ONEU7093187")
    assert e.value.__cause__.suggestion == BOX
    with pytest.raises(Exception):
        booked.execute("""INSERT INTO logistics.container (shipment_id, container_number, container_type)
                          SELECT id, 'ONEU703918', '40HC' FROM logistics.shipment""")


def test_tracking_with_the_house_bill_fails_and_says_why(tracked):
    db, _ = tracked
    hbl_tr = load_json("terminal49/api/tracking_request_hbl_failed.json")["data"]
    tracking_repo.save_tracking_request(db, "SHP-1042", provider_id=hbl_tr["id"], request_type="bill_of_lading",
                                       request_number=HBL, scac="ONEY", status="pending")
    out = tracking_service.poll(db, Terminal49("test-key", Recorded(fixture_route)))
    [flag] = tracking_repo.flags(db, "SHP-1042")
    assert flag["code"] == "tracking_failed" and "house B/L" in flag["message"]
    assert out.flags == [f"tracking_failed:{hbl_tr['id']}"]


def test_the_whole_journey_from_recorded_webhooks(tracked):
    db, c = tracked
    sfn = FakeSfn()
    # The workflow is already waiting for the loading, as it would be on day one.
    assert tracking_repo.wait_for(db, c.id, Milestone.LOADED, "tok-loaded") is None
    states, outcomes = [], []
    for name in load_json("terminal49/webhooks/sequence.json")["received_in_order"]:
        status, body = deliver(db, sfn, name)
        assert status == 200
        outcomes += [e["outcome"] for e in body["events"]]
        states.append(tracking_repo.get_container(db, c.id).state)
        if name.startswith("03_"):
            assert [t for t, _ in sfn.sent] == ["tok-loaded"]
            assert sfn.sent[0][1] == {"shipmentRef": "SHP-1042", "containerNumber": BOX, "milestone": "vessel_loaded",
                                      "at": "2026-11-03T06:20:00+00:00", "implied": False}
            # the workflow moves on and waits for the next one
            assert tracking_repo.wait_for(db, c.id, Milestone.DEPARTED, "tok-departed") is None
        if name.startswith("09_"):
            tracking_repo.wait_for(db, c.id, Milestone.ARRIVED, "tok-arrived")
            tracking_repo.wait_for(db, c.id, Milestone.DISCHARGED, "tok-discharged")
    assert outcomes.count("duplicate") == 1
    assert states[-1] == Milestone.EMPTY_IN
    # discharge came first: it released the arrival wait too, each token exactly once
    assert [t for t, _ in sfn.sent] == ["tok-loaded", "tok-departed", "tok-arrived", "tok-discharged"]
    assert sfn.sent[2][1]["implied"] is True
    tl = tracking_repo.timeline(db, "SHP-1042")
    [box] = tl["containers"]
    assert [m["milestone"] for m in box["milestones"]] == [m.value for m in list(Milestone)[1:]]
    # the arrival came later and filled its gap; nobody ever reports the warehouse delivery
    assert [m["milestone"] for m in box["milestones"] if m["implied"]] == ["delivered"]
    assert box["receivedOutOfOrder"] == ["vessel_arrived"]
    assert [e["code"] for e in box["sideEvents"]][:2] == ["transshipment_arrived", "transshipment_discharged"]
    assert box["lastFreeDay"] == "2026-12-08"                    # computed at discharge, in Newark's calendar


def test_a_wait_that_starts_after_the_event_is_released_at_once(tracked):
    db, c = tracked
    sfn = FakeSfn()
    for name in ("03_vessel_loaded.json", "04_vessel_departed.json"):
        deliver(db, sfn, name)
    import lambdas.container_flow.handler as flow
    assert flow.handler({"action": "wait", "containerId": c.id, "milestone": "vessel_departed", "token": "late"},
                        db=db, sfn=sfn) == {"released": True}
    assert flow.handler({"action": "wait", "containerId": c.id, "milestone": "vessel_arrived", "token": "t2"},
                        db=db, sfn=sfn) == {"released": False}
    assert [t for t, _ in sfn.sent] == ["late"]


def test_the_poll_sees_the_same_events_and_only_adds_what_is_new(tracked):
    db, c = tracked
    sfn = FakeSfn()
    for name in load_json("terminal49/webhooks/sequence.json")["received_in_order"][:14]:   # up to "available"
        deliver(db, sfn, name)
    assert db.execute("SELECT count(*) AS n FROM logistics.milestone_event")[0]["n"] == 12
    out = tracking_service.poll(db, Terminal49("test-key", Recorded(fixture_route)))
    outcomes = [e.outcome for e in out.events]
    assert outcomes.count("duplicate") == 12 and outcomes.count("new") == 2
    assert db.execute("SELECT count(*) AS n FROM logistics.milestone_event")[0]["n"] == 14
    # a finished container isn't asked about again
    assert tracking_service.poll(db, Terminal49("test-key", Recorded(fixture_route))).events == []


def test_polling_alone_gets_the_same_journey(tracked):
    db, c = tracked
    tracking_repo.set_provider_id(db, c.id, "c-1")
    out = tracking_service.poll(db, Terminal49("test-key", Recorded(fixture_route)))
    assert len(out.events) == 14 and tracking_repo.get_container(db, c.id).state == Milestone.EMPTY_IN


def test_a_bad_signature_changes_nothing(tracked):
    db, _ = tracked
    status, _ = deliver(db, FakeSfn(), "03_vessel_loaded.json", secret="not-the-secret")
    assert status == 401
    assert db.execute("SELECT count(*) AS n FROM logistics.milestone_event")[0]["n"] == 0


def test_eta_changes_are_kept_and_the_original_stays(tracked):
    db, _ = tracked
    seq = load_json("terminal49/webhooks/sequence.json")
    for name in seq["eta_updates"] + seq["eta_updates"][:1]:     # one repeated
        deliver(db, FakeSfn(), name)
    rows = db.execute("SELECT eta, previous_eta FROM logistics.eta_change ORDER BY observed_at")
    assert len(rows) == 3
    s = tracking_repo.shipment(db, "SHP-1042")
    assert tracking_repo.parse_ts(s["eta_original"]) == datetime.fromisoformat("2026-11-28T08:00:00-05:00")
    assert tracking_repo.parse_ts(s["eta_current"]) == datetime.fromisoformat("2026-12-03T22:00:00-05:00")


def test_the_terminals_last_free_day_wins_and_close_out_flags_the_charges(tracked):
    db, c = tracked
    seq = load_json("terminal49/webhooks/sequence.json")
    sfn = FakeSfn()
    for name in seq["received_in_order"] + [seq["lfd"]]:
        deliver(db, sfn, name)
    assert tracking_repo.get_container(db, c.id).last_free_day == date(2026, 12, 8)
    assert db.execute("SELECT lfd_source FROM logistics.container")[0]["lfd_source"] == "terminal"
    import lambdas.container_flow.handler as flow
    r = flow.handler({"action": "close_out", "containerId": c.id}, db=db, sfn=sfn)
    assert (r["demurrageDays"], r["demurrageMinor"], r["detentionDays"], r["detentionMinor"]) == (2, 30_000, 2, 25_000)
    codes = [f["code"] for f in tracking_repo.flags(db, "SHP-1042")]
    assert codes == ["demurrage_incurred", "detention_incurred"]
    flow.handler({"action": "close_out", "containerId": c.id}, db=db, sfn=sfn)     # again: no new flags
    assert len(tracking_repo.flags(db, "SHP-1042")) == 2


def test_overdue_checks_are_counted(tracked):
    db, c = tracked
    import lambdas.container_flow.handler as flow
    for n in (1, 2):
        r = flow.handler({"action": "overdue", "containerId": c.id, "milestone": "vessel_loaded",
                          "waitedSeconds": 14 * 86400}, db=db, sfn=FakeSfn())
        assert r == {"attempts": n, "milestone": "vessel_loaded"}
    msgs = [f["message"] for f in tracking_repo.flags(db, "SHP-1042")]
    assert msgs[0].startswith("ONEU7039187: no 'Loaded on board' after 14 more days (check 1)")


def test_flags_go_to_the_exception_queue_when_it_exists(tracked):
    db, c = tracked
    db.execute("CREATE SCHEMA IF NOT EXISTS ops")
    db.execute("""CREATE TABLE IF NOT EXISTS ops.exception (id bigserial PRIMARY KEY, exception_key text UNIQUE,
        type text, stage text, status text, owner_role text, title text, supplier_code text, po_number text,
        shipment_ref text, document_id bigint, amount_minor bigint, currency text, evidence jsonb,
        raised_by text, raised_at timestamptz)""")
    tracking_service.overdue(db, c.id, Milestone.LOADED, 86400)
    [row] = db.execute("SELECT type, stage, shipment_ref, raised_by FROM ops.exception")
    assert row == {"type": "milestone_overdue", "stage": "in_transit", "shipment_ref": "SHP-1042",
                   "raised_by": "tracking"}


def test_container_from_the_carrier_starts_its_own_workflow(booked):
    db = booked
    tracking_repo.record_bills(db, "SHP-1042", carrier_scac="ONEY", mbl=MBL, hbl=HBL)
    tr = load_json("terminal49/api/tracking_request_mbl_pending.json")["data"]
    tracking_repo.save_tracking_request(db, "SHP-1042", provider_id=tr["id"], request_type="bill_of_lading",
                                       request_number=MBL, scac="ONEY", status="pending")
    sfn = FakeSfn()
    import lambdas.t49_webhook.handler as h
    import os
    os.environ["STATE_MACHINE_ARN"] = "arn:aws:states:us-east-1:111122223333:stateMachine:test"
    try:
        r = h.handler(hook_event("00_tracking_request_succeeded.json"), db=db, sfn=sfn, secret=SECRET,
                      client=Terminal49("test-key", Recorded(fixture_route)))
    finally:
        del os.environ["STATE_MACHINE_ARN"]
    assert r["statusCode"] == 200
    assert sfn.started == ["SHP-1042-ONEU7039187"]
    [c] = tracking_repo.containers(db, "SHP-1042")
    assert c.number == BOX
    assert db.execute("SELECT status FROM logistics.tracking_request")[0]["status"] == "created"


def test_tracking_api(booked):
    import lambdas.tracking_api.handler as api
    db, sfn = booked, FakeSfn()

    def call(route, body=None):
        r = api.handler({"routeKey": route, "pathParameters": {"shipmentRef": "shp-1042"},
                         "body": json.dumps(body) if body is not None else None}, db=db, sfn=sfn,
                        client=Terminal49("test-key", Recorded(fixture_route)))
        return r["statusCode"], json.loads(r["body"])

    status, body = call("PUT /shipments/{shipmentRef}/bills", {"carrierScac": "ONEY", "houseBl": HBL})
    assert status == 202 and "master B/L" in body["message"]
    status, body = call("PUT /shipments/{shipmentRef}/bills", {"carrierScac": "ONEY", "masterBl": MBL, "houseBl": HBL,
                                                               "eta": "2026-11-28T08:00:00-05:00"})
    assert status == 200 and body["tracking"] == {"type": "bill_of_lading", "number": MBL, "scac": "ONEY",
                                                  "status": "pending"}
    status, body = call("POST /shipments/{shipmentRef}/containers", {"containerNumber": "ONEU7093187"})
    assert status == 400 and body["suggestion"] == BOX
    status, body = call("POST /shipments/{shipmentRef}/containers", {"containerNumber": BOX})
    assert status == 201 and body["containerNumber"] == BOX
    status, body = call("GET /shipments/{shipmentRef}/tracking")
    assert status == 200 and body["masterBl"] == MBL and body["containers"][0]["state"] == "booked"
    assert body["trackingRequests"][0]["status"] == "pending"
    assert call("GET /shipments/{shipmentRef}/nope")[0] == 404
