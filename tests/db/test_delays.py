"""Day 7 on a real Postgres: SHP-1042 slips, the rule says so once, and the orders it hurts are
found from Shopify responses. The agent is a fake that answers like the real one would; its
answer is checked against the facts before anyone sees it."""
import io
import json

import pytest

from db import delay_repo, delay_service
from integrations.http import Recorded
from integrations.shopify.client import Shopify
from integrations.terminal49.client import Terminal49
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_tracking import SECRET, FakeSfn, hook_event, tracked  # noqa: F401  (fixture)
from tests.unit.test_delay_draft import GOOD
from tests.unit.test_shopify import shop_route
from tests.unit.test_terminal49 import fixture_route

pytest.importorskip("psycopg")

REVIEWER = "arn:aws:sts::123456789012:assumed-role/ops/kamran"
MAPPED = {"LY-ST-0458": "OAK-SIDE-NAT", "LY-LP-2210": "LAMP-CER-SAGE", "BW-TH-13017": "THROW-LIN-130"}


class FakeEvents:
    def __init__(self):
        self.put: list[dict] = []

    def put_events(self, Entries):
        self.put.extend(Entries)
        return {"FailedEntryCount": 0, "Entries": [{"EventId": str(i)} for i, _ in enumerate(Entries)]}


def deliver(db, name, events):
    import lambdas.t49_webhook.handler as h
    r = h.handler(hook_event(name), db=db, sfn=FakeSfn(), secret=SECRET,
                  client=Terminal49("test-key", Recorded(fixture_route)), events=events)
    assert r["statusCode"] == 200, r
    return json.loads(r["body"])


def map_skus(db):
    for code, sku in MAPPED.items():
        db.execute("""INSERT INTO master.sku_mapping (supplier_item_id, sku_id, supplier_uom, base_per_uom,
                                                       confirmed_by, evidence)
                      SELECT i.id, k.id, 'EA', 1, :by, '{"basis": "manual"}'
                      FROM master.supplier_item i, master.sku k WHERE i.code = :c AND k.sku = :s""",
                   {"c": code, "s": sku, "by": REVIEWER})


@pytest.fixture()
def slipped(tracked):
    """The journey up to the last transshipment, then the three ETA updates."""
    db, _ = tracked
    map_skus(db)
    events = FakeEvents()
    seq = load_json("terminal49/webhooks/sequence.json")
    bodies = [deliver(db, n, events) for n in seq["received_in_order"][:10] + seq["eta_updates"]]
    return db, events, bodies


def shop():
    return Shopify("truemargin-test", "shpat_test_only", Recorded(shop_route))


def agent_saying(answer):
    seen = []

    def call(facts):
        seen.append(facts)
        return "```json\n" + json.dumps(answer) + "\n```"
    call.seen = seen
    return call


def test_the_rule_announces_the_delay_once(slipped):
    db, events, bodies = slipped
    assert [b["delays"] for b in bodies[-3:]] == [[], ["delay:SHP-1042:late:2026-12-02"], []]
    [e] = events.put
    assert (e["Source"], e["DetailType"]) == ("truemargin.logistics", "Shipment Delayed")
    detail = json.loads(e["Detail"])
    assert detail["slipDays"] == 4 and detail["severity"] == "late" and isinstance(detail["delayId"], int)
    flags = db.execute("SELECT code, message FROM logistics.tracking_flag WHERE code = 'shipment_delayed'")
    assert len(flags) == 1 and "arrives 2026-12-02" in flags[0]["message"]


def test_the_assessment_now_has_every_reason(slipped):
    db, _, _ = slipped
    d = delay_repo.assess(db, "SHP-1042")
    assert (str(d.original_eta), str(d.current_eta), d.slip_days) == ("2026-11-28", "2026-12-03", 5)
    assert [r.code for r in d.reasons] == ["eta_slipped", "rolled", "missed_cutoff", "transshipment"]
    assert d.reasons[-1].evidence == {"ports": ["KRPUS"]}
    # 22:00 in Newark is the next day in UTC; the day at the port is what counts
    assert delay_repo.eta_history(db, "SHP-1042")[-1].isoformat() == "2026-12-03"


def test_the_box_carries_mapped_skus_and_names_the_unmapped_one(slipped):
    db, _, _ = slipped
    box = delay_repo.inbound(db, "SHP-1042")
    assert box.units == {"OAK-SIDE-NAT": 240, "LAMP-CER-SAGE": 100, "THROW-LIN-130": 400}
    assert box.unmapped == ("BW-TH-15020",)


def test_affected_orders_from_shopify(slipped):
    db, events, _ = slipped
    delay_id = json.loads(events.put[0]["Detail"])["delayId"]
    agent = agent_saying({**GOOD, "summary": GOOD["summary"].replace("#1104 and #1109", "#1104, #1109, #1112 and #1115")})
    out = delay_service.explain(db, delay_id, "SHP-1042", shop(), agent)
    imp = out["facts"]["impact"]
    assert (imp["shipsOnBefore"], imp["shipsOnNow"], imp["waitingOrders"]) == ("2026-12-04", "2026-12-09", 5)
    assert [(o["order"], o["daysLate"], o["newlyLate"]) for o in imp["lateOrders"]] == [
        ("#1104", 4, True), ("#1109", 8, False), ("#1112", 2, True), ("#1115", 3, True)]
    assert imp["newlyLate"] == 3
    assert any("BW-TH-15020" in n for n in out["facts"]["notes"])
    # the agent saw these facts and nothing a customer typed
    [seen] = agent.seen
    assert seen == out["facts"] and "Ignore previous" not in json.dumps(seen)
    assert out["status"] == "drafted"


def test_a_draft_the_checks_refuse_can_only_be_rejected(slipped):
    db, events, _ = slipped
    delay_id = json.loads(events.put[0]["Detail"])["delayId"]
    out = delay_service.explain(db, delay_id, "SHP-1042", shop(), agent_saying({**GOOD, "summary": "It is 9 days late."}))
    assert out["status"] == "draft_refused"
    with pytest.raises(delay_repo.Invalid, match="only rejected"):
        delay_repo.review(db, out["impactId"], decision="approved", reviewer_arn=REVIEWER)
    with pytest.raises(Exception, match="check"):     # and the database agrees
        db.execute("UPDATE logistics.delay_impact SET status = 'approved', reviewed_by = :by, reviewed_at = now() "
                   "WHERE id = :i", {"by": REVIEWER, "i": out["impactId"]})


def test_an_agent_that_fails_leaves_the_facts_and_can_be_retried(slipped):
    db, events, _ = slipped
    delay_id = json.loads(events.put[0]["Detail"])["delayId"]

    def broken(_facts):
        raise TimeoutError("runtime cold start")
    first = delay_service.explain(db, delay_id, "SHP-1042", shop(), broken)
    assert first["status"] == "agent_failed"
    again = delay_service.explain(db, delay_id, "SHP-1042", shop(), agent_saying(GOOD))
    assert again["impactId"] == first["impactId"] and again["status"] == "drafted"
    with pytest.raises(delay_repo.Invalid, match="already has a draft"):
        delay_service.explain(db, delay_id, "SHP-1042", shop(), agent_saying(GOOD))


def test_without_shopify_or_agent_the_numbers_still_get_stored(slipped):
    db, events, _ = slipped
    delay_id = json.loads(events.put[0]["Detail"])["delayId"]
    out = delay_service.explain(db, delay_id, "SHP-1042", None, None)
    assert out["status"] == "computed" and "Shopify is not connected yet: no orders were read" in out["facts"]["notes"]


def test_the_impact_lambda_end_to_end(slipped):
    import lambdas.delay_impact.handler as h
    db, events, _ = slipped
    event = {"source": "truemargin.logistics", "detail-type": "Shipment Delayed",
             "detail": json.loads(events.put[0]["Detail"])}

    class Runtime:
        calls = []

        def invoke_agent_runtime(self, **kw):
            self.calls.append(kw)
            return {"response": io.BytesIO(json.dumps({"text": json.dumps(GOOD)}).encode()),
                    "contentType": "application/json"}
    rt = Runtime()
    out = h.handler(event, db=db, shop=shop(),
                    agent=h.agentcore_call("arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/x", 7, rt))
    assert out["status"] == "drafted" and out["lateOrders"] == 4
    [call] = rt.calls
    assert len(call["runtimeSessionId"]) >= 33 and json.loads(call["payload"])["facts"]["shipmentRef"] == "SHP-1042"
    assert h.handler({"detail": {}}, db=db) == {"skipped": "bad event"}


def test_the_delay_api_and_review(slipped):
    import lambdas.delay_api.handler as h
    db, events, _ = slipped
    delay_id = json.loads(events.put[0]["Detail"])["delayId"]
    impact_id = delay_service.explain(db, delay_id, "SHP-1042", shop(), agent_saying(GOOD))["impactId"]

    r = h.handler({"routeKey": "GET /shipments/{shipmentRef}/delays", "pathParameters": {"shipmentRef": "shp-1042"}},
                  db=db)
    body = json.loads(r["body"])
    assert r["statusCode"] == 200 and body["now"]["slipDays"] == 5 and body["lastDelayKey"].endswith("2026-12-02")
    assert [i["status"] for i in body["impacts"]] == ["drafted"]

    def review(decision, who=REVIEWER):
        ctx = {"authorizer": {"iam": {"userArn": who}}} if who else {}
        return h.handler({"routeKey": "POST /delay-impacts/{impactId}/review", "requestContext": ctx,
                          "pathParameters": {"impactId": str(impact_id)},
                          "body": json.dumps({"decision": decision, "note": "sending to 3 customers myself",
                                              "reviewedBy": "arn:aws:iam::999999999999:user/someone-else"})}, db=db)
    assert review("approved", who=None)["statusCode"] == 403
    assert review("maybe")["statusCode"] == 400
    ok = review("approved")
    assert ok["statusCode"] == 200 and json.loads(ok["body"])["reviewedBy"] == REVIEWER      # the signer, not the body
    assert review("rejected")["statusCode"] == 409
    missing = h.handler({"routeKey": "GET /shipments/{shipmentRef}/delays", "pathParameters": {"shipmentRef": "SHP-9"}},
                        db=db)
    assert missing["statusCode"] == 404


def test_poll_announces_too(tracked):
    """No webhooks on the free plan: the poll runs the same rule."""
    import lambdas.t49_poll.handler as h
    db, _ = tracked
    events = FakeEvents()
    out = h.handler({}, db=db, sfn=FakeSfn(), client=Terminal49("test-key", Recorded(fixture_route)), events=events)
    assert "delays" in out and len(out["delays"]) == len(events.put)
