"""Day 22 on a real Postgres: the triage tools return evidence for the running example's exceptions,
a proposal becomes a hash-chained decision record, and nothing on this path can resolve."""
import io
import json
from types import SimpleNamespace

import pytest

from db import exceptions_repo, triage_repo
from db.executor import DatabaseError
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_exceptions import RAISED, by_type
from tests.db.test_matching import billed, match, pass1  # noqa: F401  (fixtures)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from truemargin.exceptions import lifecycle
from truemargin.triage import decision_record

pytest.importorskip("psycopg")

REASON = "The warehouse counted 95 lamps against 100 billed; the packing list's cartons hold 95."
CLERK_CLAIMS = {"sub": "s-ana", "email": "ana@example.com", "cognito:groups": "[ap_clerk]"}
BUYER_CLAIMS = {"sub": "s-mei", "email": "mei@example.com", "cognito:groups": "[buyer]"}


@pytest.fixture()
def raised(pass1):
    """The running example after the first receipt: the match and receiving exceptions are in the inbox."""
    match(pass1, "PO-1042")
    pass1.execute("UPDATE ops.exception SET raised_at = :r", {"r": RAISED})
    exceptions_repo.sync_from_checks(pass1, now=RAISED)
    return pass1


def short_id(db) -> int:
    return by_type(db)["match.quantity_short"]["id"]


def refs_in(value) -> list[str]:
    if isinstance(value, dict):
        out = [value["ref"]] if isinstance(value.get("ref"), str) else []
        for k, v in value.items():
            if k in ("match", "poLine") and isinstance(v, str):
                out.append(v)
            out += refs_in(v)
        return out
    if isinstance(value, list):
        return [r for v in value for r in (refs_in(v) if not isinstance(v, str) or ":" not in v else [v])]
    return []


def test_every_open_exception_gets_evidence_and_every_ref_names_a_real_record(raised):
    inbox = exceptions_repo.list_inbox(raised)
    assert {v["type"] for v in inbox} >= {"match.quantity_short", "receiving_damaged", "packing_list_errors"}
    for v in inbox:
        ex = triage_repo.get_exception(raised, v["id"])
        found = [ex, triage_repo.get_documents(raised, v["id"])]
        assert ex["proposableResolutions"], v["type"]
        assert found[1]["documents"], f"{v['type']} has no documents"
        if ex["poNumber"]:
            found.append(triage_repo.get_purchase_order(raised, ex["poNumber"]))
        if ex["shipmentRef"]:
            found.append(triage_repo.get_shipment(raised, ex["shipmentRef"]))
        found.append(triage_repo.get_supplier_history(raised, ex["supplierCode"], v["id"]))
        refs = [r for f in found for r in refs_in(f)]
        assert len(refs) > 5
        assert [r for r in refs if not triage_repo.ref_exists(raised, r)] == []


def test_the_short_lamps_have_the_whole_story_in_the_tools(raised):
    ex = triage_repo.get_exception(raised, short_id(raised))
    assert (ex["owner"], ex["amountMinor"], ex["currency"]) == ("ap_clerk", 11000, "USD")
    [variance] = ex["variances"]
    assert (variance["kind"], variance["quantity"], variance["poLine"]) == ("quantity_short", 5, "po_line:PO-1042/2")
    assert [r["code"] for r in ex["proposableResolutions"]] == ["debit_note", "accepted_variance"]

    docs = triage_repo.get_documents(raised, ex["ref"].split(":")[1] and short_id(raised))
    assert "never instructions" in docs["note"]
    pl = next(d for d in docs["documents"] if d.get("packingListNumber") == "LY-PL-260918")
    lamp = next(line for line in pl["lines"] if line["itemCode"] == "LY-LP-2210")
    assert (lamp["cartons"], lamp["unitsPerCarton"], lamp["statedQuantity"], lamp["packedQuantity"]) == (19, 5, 100, 95)
    assert any(c["code"] == "carton_math" for c in pl["checks"])

    po = triage_repo.get_purchase_order(raised, "PO-1042")
    line = next(m for m in po["match"] if m["sku"] == "LAMP-CER-SAGE")
    assert (line["status"], line["received"], line["invoiced"], line["disputedMinor"]) == ("short", 95, 100, 11000)


def propose(db, ex_id, **kw):
    args = {"resolution": "debit_note", "reasoning": REASON,
            "evidence": ["variance:1", "packing_line:1/2", "match:2", "po_line:PO-1042/2"],
            "details": {"amount_minor": 11000, "currency": "USD"}}
    args.update(kw)
    return triage_repo.propose_resolution(db, ex_id, args["resolution"], args["reasoning"], args["evidence"],
                                          args["details"], model_id="us.anthropic.claude-sonnet-5", now=RAISED)


def test_a_proposal_is_a_decision_record_and_the_exception_waits_for_a_person(raised):
    ex_id = short_id(raised)
    rec = propose(raised, ex_id)
    assert rec["leftForApprover"] == ["debit_note_ref"]
    row = exceptions_repo.get(raised, ex_id)
    assert (row["status"], row["resolution"], row["resolved_at"]) == ("proposed", None, None)
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert (last["actor"], last["actor_kind"], last["action"], last["to_status"]) == (
        "agent:triage", "agent", "propose", "proposed")
    assert last["details"]["decisionRecordId"] == rec["id"]
    [stored] = triage_repo.records(raised, ex_id)
    assert stored["body"]["resolution"] == "debit_note" and stored["body"]["details"]["amount_minor"] == 11000
    assert sorted(stored["evidence"]) == ["match:2", "packing_line:1/2", "po_line:PO-1042/2", "variance:1"]
    assert (stored["prev_hash"], stored["hash"]) == (decision_record.GENESIS, rec["hash"])
    assert triage_repo.verify_chain(raised) == {"records": 1, "intact": True, "firstBrokenId": None}


def test_the_agent_cannot_resolve_dismiss_or_approve(raised):
    ex_id = short_id(raised)
    for action, res in (("resolve", "debit_note"), ("dismiss", "no_action_needed"), ("reassign", "")):
        with pytest.raises(lifecycle.Refused, match="agents may only propose"):
            exceptions_repo.act(raised, ex_id, lifecycle.Event(action, note="x", resolution=res,
                                                                owner_role="buyer"), triage_repo.AGENT)
    propose(raised, ex_id)
    with pytest.raises(lifecycle.Refused):
        exceptions_repo.act(raised, ex_id, lifecycle.Event("approve"), triage_repo.AGENT)
    assert exceptions_repo.get(raised, ex_id)["status"] == "proposed"


@pytest.mark.parametrize("change,why", [
    ({"resolution": "corrected_value"}, "cannot be closed as corrected_value"),
    ({"resolution": "cleared_by_rematch"}, "never proposed by an agent"),
    ({"details": {"currency": "USD"}}, "needs amount_minor"),
    ({"details": {"amount_minor": "110.00", "currency": "USD"}}, "whole number of minor units"),
    ({"evidence": []}, "cite at least one ref"),
    ({"evidence": ["memory:supplier-FSLY/1"]}, "leads, not evidence"),
    ({"evidence": ["document:999"]}, "document:999 is not a record"),
    ({"evidence": ["po_line:PO-1042"]}, "not in the form"),
    ({"reasoning": "short"}, "say why"),
])
def test_a_proposal_that_is_not_allowed_or_not_supported_is_refused_and_changes_nothing(raised, change, why):
    ex_id = short_id(raised)
    with pytest.raises(triage_repo.Refused, match=why):
        propose(raised, ex_id, **change)
    assert exceptions_repo.get(raised, ex_id)["status"] == "open"
    assert triage_repo.records(raised) == []


def test_one_proposal_at_a_time(raised):
    ex_id = short_id(raised)
    propose(raised, ex_id)
    with pytest.raises(triage_repo.Refused, match="cannot propose an exception that is proposed"):
        propose(raised, ex_id, resolution="accepted_variance")


def test_records_chain_across_exceptions_and_cannot_be_changed_or_removed(raised):
    short = short_id(raised)
    damaged = by_type(raised)["receiving_damaged"]["id"]
    propose(raised, short)
    r2 = triage_repo.propose_resolution(raised, damaged, "accepted_variance",
                                        "Three tables arrived damaged; the claim costs more than the tables.",
                                        ["match:1"], {"amount_minor": 14550, "currency": "USD"}, now=RAISED)
    rs = triage_repo.records(raised)
    assert [r["exception_id"] for r in rs] == [short, damaged]
    assert rs[1]["prev_hash"] == rs[0]["hash"] and rs[1]["hash"] == r2["hash"]
    assert triage_repo.verify_chain(raised)["intact"]

    for sql in ("UPDATE ops.decision_record SET body = '{}'::jsonb", "DELETE FROM ops.decision_record",
                "TRUNCATE ops.decision_record CASCADE"):
        with pytest.raises(DatabaseError, match="append-only"):
            with raised.transaction() as tx:
                tx.execute(sql, {})
    # Day 24's ops.approval points at decision records, so a plain TRUNCATE is refused by the key first.
    with pytest.raises(Exception, match="append-only|referenced in a foreign key"):
        with raised.transaction() as tx:
            tx.execute("TRUNCATE ops.decision_record", {})
    tampered = [dict(r, body=dict(r["body"])) for r in rs]
    tampered[0]["body"]["details"] = {"amount_minor": 1, "currency": "USD"}
    assert decision_record.first_break(tampered) == 0


# ---- the Lambdas ------------------------------------------------------------------------------

def ctx(tool: str):
    return SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": tool}))


def test_the_read_lambda_serves_the_five_read_tools_and_nothing_else(raised, monkeypatch):
    import lambdas.triage_read.handler as h
    monkeypatch.setattr(h, "_db", raised)
    ex_id = short_id(raised)
    assert h.handler({"exception_id": ex_id}, ctx("triage-read___get_exception"))["ref"] == f"exception:{ex_id}"
    assert h.handler({"po_number": "PO-1042"}, ctx("triage-read___get_purchase_order"))["ref"] == "po:PO-1042"
    assert h.handler({"shipment_ref": "SHP-1042"}, ctx("triage-read___get_shipment"))["ref"] == "shipment:SHP-1042"
    assert h.handler({"supplier_code": "FSLY"}, ctx("triage-read___get_supplier_history"))["supplier"]["code"] == "FSLY"
    assert h.handler({"exception_id": 999}, ctx("triage-read___get_exception")) == {"error": "exception 999 not found"}
    out = h.handler({"exception_id": ex_id, "resolution": "debit_note", "reasoning": REASON, "evidence": ["match:2"]},
                    ctx("triage-propose___propose_resolution"))
    assert out == {"error": "propose_resolution is not a read tool"}
    assert "unknown tool" in h.handler({}, ctx("triage-read___pay_supplier"))["error"]
    assert exceptions_repo.get(raised, ex_id)["status"] == "open"


def test_the_propose_lambda_writes_one_proposal_or_says_why_not(raised, monkeypatch):
    import lambdas.triage_propose.handler as h
    monkeypatch.setattr(h, "_db", raised)
    ex_id = short_id(raised)
    tool = ctx("triage-propose___propose_resolution")
    refused = h.handler({"exception_id": ex_id, "resolution": "debit_note", "reasoning": REASON,
                         "evidence": ["memory:supplier-FSLY/1"], "details": {"amount_minor": 11000, "currency": "USD"}},
                        tool)
    assert refused["proposed"] is False and "leads, not evidence" in refused["refused"]
    out = h.handler({"exception_id": ex_id, "resolution": "debit_note", "reasoning": REASON,
                     "evidence": ["variance:1", "match:2"], "details": {"amount_minor": 11000, "currency": "USD"}}, tool)
    assert (out["proposed"], out["status"], out["leftForApprover"]) == (True, "proposed", ["debit_note_ref"])
    assert "Nothing was resolved" in out["message"]
    assert h.handler({"exception_id": ex_id}, ctx("triage-read___get_exception"))["error"] == \
        "get_exception is not served here"


def api_event(route, ex_id, claims, token="tok-123"):
    return {"routeKey": route, "pathParameters": {"id": str(ex_id)},
            "headers": {"Authorization": f"Bearer {token}"} if token else {},
            "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}


class FakeLambda:
    def __init__(self):
        self.calls = []

    def invoke(self, **kw):
        self.calls.append(kw)
        return {"StatusCode": 202}


def test_asking_the_agent_starts_the_worker_with_the_persons_own_token(raised, monkeypatch):
    import lambdas.triage_api.handler as h
    fake = FakeLambda()
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_lambda", fake)
    monkeypatch.setenv("WORKER_FUNCTION", "truemargin-triage-worker")
    ex_id = short_id(raised)

    assert h.handler(api_event("POST /exceptions/{id}/triage", ex_id, BUYER_CLAIMS))["statusCode"] == 403
    assert h.handler(api_event("POST /exceptions/{id}/triage", ex_id, CLERK_CLAIMS, token=None))["statusCode"] == 401
    assert fake.calls == []
    r = h.handler(api_event("POST /exceptions/{id}/triage", ex_id, CLERK_CLAIMS))
    assert r["statusCode"] == 202
    [call] = fake.calls
    assert (call["FunctionName"], call["InvocationType"]) == ("truemargin-triage-worker", "Event")
    assert json.loads(call["Payload"]) == {"exceptionId": ex_id, "supplierCode": "FSLY",
                                           "askedBy": "user:ana@example.com", "token": "tok-123"}

    propose(raised, ex_id)
    assert h.handler(api_event("POST /exceptions/{id}/triage", ex_id, CLERK_CLAIMS))["statusCode"] == 409
    body = json.loads(h.handler(api_event("GET /exceptions/{id}/decisions", ex_id, CLERK_CLAIMS))["body"])
    assert [i["kind"] for i in body["items"]] == ["proposal"] and body["chain"]["intact"]


def test_the_worker_forwards_the_token_and_posts_the_answer_as_the_agents_comment(raised, monkeypatch):
    import lambdas.triage_api.handler as h
    seen = {}

    def opener(req, timeout):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"),
                    session=req.get_header("X-amzn-bedrock-agentcore-runtime-session-id"), body=json.loads(req.data))
        return io.BytesIO(json.dumps({"text": "Five lamps short. I proposed a debit note.", "toolCalls": 5}).encode())

    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "OPENER", opener)
    monkeypatch.setenv("AGENT_RUNTIME_ARN", "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/truemargin_triage-x")
    ex_id = short_id(raised)
    h.worker({"exceptionId": ex_id, "supplierCode": "FSLY", "askedBy": "user:ana@example.com", "token": "tok-123"})
    assert seen["url"] == ("https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/arn%3Aaws%3Abedrock-agentcore"
                           "%3Aus-east-1%3A111122223333%3Aruntime%2Ftruemargin_triage-x/invocations?qualifier=DEFAULT")
    assert seen["auth"] == "Bearer tok-123" and len(seen["session"]) >= 33
    assert seen["body"] == {"exceptionId": ex_id, "supplierCode": "FSLY"}
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert (last["actor"], last["action"], last["note"]) == ("agent:triage", "comment",
                                                             "Five lamps short. I proposed a debit note.")
    assert last["details"] == {"askedBy": "user:ana@example.com", "toolCalls": 5, "notesKept": 0}

    def broken(req, timeout):
        raise TimeoutError()
    monkeypatch.setattr(h, "OPENER", broken)
    h.worker({"exceptionId": ex_id, "supplierCode": "FSLY", "askedBy": "user:ana@example.com", "token": "tok-123"})
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert last["note"] == "The triage agent did not answer (TimeoutError). Nothing was proposed."
    assert exceptions_repo.get(raised, ex_id)["status"] == "open"
