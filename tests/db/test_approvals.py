"""Day 24 on a real Postgres: an agent's proposal waits for the right person, who decides from a packet
that shows the numbers, the evidence and what approving does. The decision is recorded first, then
handed back to the workflow, and the database refuses anything that skips a person."""
import json
from datetime import timedelta

import pytest

from db import approvals_repo, exceptions_repo, triage_repo
from db.executor import DatabaseError
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_exceptions import RAISED
from tests.db.test_matching import billed, pass1  # noqa: F401  (fixtures)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from tests.db.test_triage import propose, raised, short_id  # noqa: F401  (fixture)
from truemargin.approvals import rights
from truemargin.exceptions import lifecycle

pytest.importorskip("psycopg")

ANA = lifecycle.Actor("user:ana@example.com", "person", ("ap_clerk",))          # AP clerk
BEN = lifecycle.Actor("user:ben@example.com", "person", ("ap_clerk",))          # another AP clerk
CARA = lifecycle.Actor("user:cara@example.com", "person", ("controller",))      # controller
MEI = lifecycle.Actor("user:mei@example.com", "person", ("buyer",))
LATER = RAISED + timedelta(hours=2)


def waiting(db, token="tok-1"):
    """The lamps' debit-note proposal, waiting for a person."""
    ex_id = short_id(db)
    rec = propose(db, ex_id)
    out = approvals_repo.request(db, exception_id=ex_id, proposal_record_id=rec["id"], task_token=token,
                                 execution_name=f"approval-{ex_id}-{rec['id']}", now=RAISED)
    return ex_id, rec, out


def decide(db, ex_id, actor, decision="approve", **kw):
    p = approvals_repo.packet(db, ex_id, actor, now=LATER)
    kw.setdefault("fills", {"debit_note_ref": "DN-0007"} if decision == "approve" else {})
    return approvals_repo.decide(db, ex_id, actor, decision=decision, packet_hash_seen=p["packetHash"],
                                 now=LATER, **kw)


def test_a_proposal_waits_on_the_owner_and_the_packet_shows_what_there_is_to_judge(raised):
    ex_id, rec, out = waiting(raised)
    assert out == {"waiting": True, "approvalId": out["approvalId"], "requiredRole": "ap_clerk"}
    row = exceptions_repo.get(raised, ex_id)
    assert row["status"] == "awaiting_approval"
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert (last["actor"], last["action"], last["to_status"]) == ("system:approvals", "send_for_approval",
                                                                   "awaiting_approval")
    assert "110.00 USD at risk, under the 2,500.00 USD limit" in last["note"]

    p = approvals_repo.packet(raised, ex_id, ANA, now=LATER)
    assert (p["status"], p["canDecide"], p["canEscalate"], p["atRiskUsdMinor"]) == ("pending", True, True, 11000)
    assert p["proposal"]["resolution"] == "debit_note" and p["proposal"]["recordId"] == rec["id"]
    assert p["proposal"]["leftForApprover"] == ["debit_note_ref"]
    labels = {e["ref"]: e for e in p["evidence"]}
    assert set(labels) == {"variance:1", "packing_line:1/2", "match:2", "po_line:PO-1042/2"}
    assert not any(e["missing"] for e in p["evidence"])
    assert "quantity short: 5 units, 110.00 USD" in labels["variance:1"]["label"]
    assert "19 cartons of 5, 95 packed" in labels["packing_line:1/2"]["label"]
    quantity = next(r for r in p["diff"]["rows"] if r[0].endswith("LAMP-CER-SAGE: quantity"))
    assert quantity[1:] == [100, 100, 95, 95]
    assert "debit note" in p["onApprove"] and "Nothing is paid" in p["onApprove"]
    assert p["policy"]["alone"] in (True, False) and p["policy"]["reason"]
    assert [r["code"] for r in p["resolutions"]] == ["debit_note", "accepted_variance"]
    assert len(p["packetHash"]) == 64

    assert approvals_repo.packet(raised, ex_id, MEI, now=LATER)["canDecide"] is False
    assert "waits on the ap clerk" in approvals_repo.packet(raised, ex_id, MEI, now=LATER)["whyNot"]


def test_approving_resolves_it_for_the_person_and_hands_back_the_token(raised):
    ex_id, rec, out = waiting(raised)
    res = decide(raised, ex_id, ANA, note="Matches the count")
    assert (res["token"], res["repeat"]) == ("tok-1", False)
    assert res["output"] == {"decision": "approve", "approvalId": out["approvalId"],
                             "decisionRecordId": res["decisionRecordId"], "decidedBy": ANA.id,
                             "resolution": "debit_note",
                             "details": {"amount_minor": 11000, "currency": "USD", "debit_note_ref": "DN-0007"}}
    row = exceptions_repo.get(raised, ex_id)
    assert (row["status"], row["resolution"], row["resolved_by"]) == ("resolved", "debit_note", ANA.id)
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert (last["actor"], last["action"], last["details"]["decidedBy"]) == ("system:approvals", "approve", ANA.id)
    [_, approval] = triage_repo.records(raised, ex_id)
    assert (approval["kind"], approval["actor"], approval["actor_kind"]) == ("approval", ANA.id, "person")
    assert approval["body"]["proposalRecordId"] == rec["id"]
    assert approval["body"]["details"]["debit_note_ref"] == "DN-0007"
    assert triage_repo.verify_chain(raised)["intact"] is True
    [a] = approvals_repo.approvals(raised, ex_id)
    assert (a["status"], a["decided_by"], a["decided_roles"], a["resumed_at"]) == ("approved", ANA.id, ["ap_clerk"],
                                                                                  None)
    approvals_repo.mark_resumed(raised, a["id"], LATER)
    assert approvals_repo.approvals(raised, ex_id)[0]["resumed_at"] is not None


def day13_note(db, ex_id, number="DN-2026-0001", status="pending_decision"):
    decided = status in ("approved", "rejected", "applied")
    db.execute("""INSERT INTO matching.debit_note (note_number, variance_key, exception_id, supplier_code, po_number,
                      line_no, item_code, sku, invoice_number, currency, invoiced, received, quantity, unit_price_minor,
                      amount_minor, amount_usd_minor, liability, reason, issue_date, status, draft_pdf_sha256,
                      draft_pdf_key, drafted_by, decision, settlement, decision_reason, decided_by, decided_at, task_token)
                  VALUES (:n, :k, :e, 'FSLY', 'PO-1042', 2, 'LY-CER-SAGE', 'LAMP-CER-SAGE', 'LY-CI-260918', 'USD', 100,
                          95, 5, 2200, 11000, 11000, '{}', 'Five lamps short', DATE '2026-12-03', :s, repeat('a', 64),
                          'dn/x.pdf', 'arn:aws:sts::123456789012:assumed-role/clerk/ana', :d, :set, :why, :by, :at,
                          :tok)""",
               {"n": number, "k": f"test:{number}", "e": ex_id, "s": status,
                "d": ("reject" if status == "rejected" else "approve_credit") if decided else None,
                "set": "credit_next_po" if decided and status != "rejected" else None,
                "why": "Supplier showed all 100 left the factory" if status == "rejected" else None,
                "tok": "dn-token" if status == "pending_decision" else None,
                "by": "arn:aws:sts::123456789012:assumed-role/clerk/ben" if decided else None,
                "at": LATER if decided else None})


def test_a_day_13_debit_note_is_decided_on_its_own_screen_not_twice(raised):
    ex_id, rec, out = waiting(raised)
    day13_note(raised, ex_id)
    with pytest.raises(rights.Refused, match="decided on the debit notes screen"):
        decide(raised, ex_id, ANA, fills={"debit_note_ref": "DN-2026-0001"})
    assert exceptions_repo.get(raised, ex_id)["status"] == "awaiting_approval"
    raised.execute("""UPDATE matching.debit_note SET status = 'approved', decision = 'approve_credit',
                      settlement = 'credit_next_po', task_token = NULL, decided_at = now(),
                      decided_by = 'arn:aws:sts::123456789012:assumed-role/clerk/ben'""", {})
    with pytest.raises(rights.Refused, match="debit note is DN-2026-0001, not DN-0007"):
        decide(raised, ex_id, ANA)
    res = decide(raised, ex_id, ANA, fills={"debit_note_ref": "DN-2026-0001"})
    assert res["output"]["details"]["debit_note_ref"] == "DN-2026-0001"
    assert exceptions_repo.get(raised, ex_id)["status"] == "resolved"


def test_a_rejected_day_13_note_cannot_be_approved_here(raised):
    ex_id, rec, out = waiting(raised)
    day13_note(raised, ex_id, status="rejected")
    with pytest.raises(rights.Refused, match="was rejected"):
        decide(raised, ex_id, ANA, fills={"debit_note_ref": "DN-2026-0001"})
    assert decide(raised, ex_id, ANA, "reject", note="Supplier proved it shipped all 100")["output"]["decision"] \
        == "reject"


def test_rejecting_sends_it_back_to_the_owner_with_the_reason(raised):
    ex_id, _, _ = waiting(raised)
    with pytest.raises(rights.Refused, match="needs a note"):
        decide(raised, ex_id, ANA, "reject")
    res = decide(raised, ex_id, ANA, "reject", note="The warehouse recounted: all 100 lamps are there.")
    assert res["output"]["decision"] == "reject"
    row = exceptions_repo.get(raised, ex_id)
    assert (row["status"], row["resolution"]) == ("open", None)
    assert exceptions_repo.events(raised, ex_id)[-1]["note"].startswith("The warehouse recounted")
    assert [r["kind"] for r in triage_repo.records(raised, ex_id)] == ["proposal", "rejection"]


def test_an_edit_records_both_what_was_proposed_and_what_was_approved(raised):
    ex_id, _, _ = waiting(raised)
    decide(raised, ex_id, ANA, "edit", resolution="debit_note", details={"amount_minor": 9900, "currency": "USD"},
           fills={"debit_note_ref": "DN-0008"}, note="Supplier agreed to 99.00 on the phone")
    [_, rec] = triage_repo.records(raised, ex_id)
    b = rec["body"]
    assert rec["kind"] == "edited_approval"
    assert b["proposed"]["details"]["amount_minor"] == 11000
    assert b["approved"]["details"] == {"amount_minor": 9900, "currency": "USD", "debit_note_ref": "DN-0008"}
    assert b["changed"] == ["details.amount_minor"]
    row = exceptions_repo.get(raised, ex_id)
    assert (row["status"], row["resolved_by"]) == ("resolved", ANA.id)
    assert approvals_repo.approvals(raised, ex_id)[0]["status"] == "edited"


def test_only_a_person_with_the_role_decides_and_the_clerk_stays_under_the_limit(raised):
    ex_id, _, _ = waiting(raised)
    with pytest.raises(rights.Refused, match="waits on the ap clerk") as e:
        decide(raised, ex_id, MEI)
    assert e.value.kind == "forbidden"
    with pytest.raises(rights.Refused, match="only a person"):
        decide(raised, ex_id, triage_repo.AGENT)
    with pytest.raises(rights.Refused, match="over your 2,500.00 USD limit"):
        decide(raised, ex_id, ANA, "edit", resolution="accepted_variance",
               details={"amount_minor": 300_000, "currency": "USD"}, note="bigger than it looked")
    assert exceptions_repo.get(raised, ex_id)["status"] == "awaiting_approval"
    assert [r["kind"] for r in triage_repo.records(raised, ex_id)] == ["proposal"]


def test_escalating_hands_it_to_the_controller_and_the_escalator_cannot_decide_it(raised):
    ex_id, rec, first = waiting(raised)
    res = decide(raised, ex_id, ANA, "escalate", note="The supplier disputes the count; controller's call.")
    assert res["output"] == {"decision": "escalate", "approvalId": first["approvalId"],
                             "decisionRecordId": res["decisionRecordId"], "decidedBy": ANA.id,
                             "requiredRole": "controller", "requestedBy": ANA.id}
    assert exceptions_repo.get(raised, ex_id)["status"] == "awaiting_approval"
    # the workflow comes back for the controller with a new token
    second = approvals_repo.request(raised, exception_id=ex_id, proposal_record_id=rec["id"], task_token="tok-2",
                                    execution_name=f"approval-{ex_id}-{rec['id']}", requested_by=ANA.id,
                                    required_role="controller", escalated_from=first["approvalId"], now=LATER)
    assert (second["waiting"], second["requiredRole"]) == (True, "controller")
    a1, a2 = approvals_repo.approvals(raised, ex_id)
    assert (a1["status"], a1["resumed_at"] is not None) == ("escalated", True)
    assert (a2["required_role"], a2["requested_by"]) == ("controller", ANA.id)

    p = approvals_repo.packet(raised, ex_id, CARA, now=LATER)
    assert (p["canDecide"], p["canEscalate"]) == (True, False)
    assert [e["kind"] for e in p["earlier"]] == ["escalation"]
    with pytest.raises(rights.Refused, match="waits on the controller"):
        decide(raised, ex_id, BEN)
    with pytest.raises(rights.Refused, match="no one above"):
        decide(raised, ex_id, CARA, "escalate", note="no one above me")
    ana_too = lifecycle.Actor(ANA.id, "person", ("ap_clerk", "controller"))
    with pytest.raises(rights.Refused, match="someone else decides"):
        decide(raised, ex_id, ana_too)
    res = decide(raised, ex_id, CARA, note="Agreed with the count")
    row = exceptions_repo.get(raised, ex_id)
    assert (row["status"], row["resolved_by"]) == ("resolved", CARA.id)
    assert [r["kind"] for r in triage_repo.records(raised, ex_id)] == ["proposal", "escalation", "approval"]


def test_a_decision_on_a_packet_that_changed_is_refused(raised):
    ex_id, _, _ = waiting(raised)
    stale = approvals_repo.packet(raised, ex_id, ANA, now=LATER)["packetHash"]
    raised.execute("UPDATE ops.exception SET title = title || ' (amended)' WHERE id = :i", {"i": ex_id})
    with pytest.raises(rights.Refused, match="has changed since you opened it") as e:
        approvals_repo.decide(raised, ex_id, ANA, decision="approve", packet_hash_seen=stale,
                              fills={"debit_note_ref": "DN-1"}, now=LATER)
    assert e.value.kind == "changed"
    decide(raised, ex_id, ANA)


def test_sending_the_same_decision_twice_only_resends_and_another_decision_is_refused(raised):
    ex_id, _, _ = waiting(raised)
    h = approvals_repo.packet(raised, ex_id, ANA, now=LATER)["packetHash"]
    first = approvals_repo.decide(raised, ex_id, ANA, decision="approve", packet_hash_seen=h,
                                  fills={"debit_note_ref": "DN-1"}, now=LATER)
    again = approvals_repo.decide(raised, ex_id, ANA, decision="approve", packet_hash_seen=h,
                                  fills={"debit_note_ref": "DN-1"}, now=LATER)
    assert (again["repeat"], again["decisionRecordId"], again["token"]) == (True, first["decisionRecordId"], "tok-1")
    assert again["output"] == first["output"]
    with pytest.raises(rights.Refused, match="already approved by user:ana") as e:
        approvals_repo.decide(raised, ex_id, BEN, decision="reject", packet_hash_seen=h, note="too late for this",
                              now=LATER)
    assert e.value.kind == "state"
    assert len(triage_repo.records(raised, ex_id)) == 2


def test_a_decision_the_workflow_never_heard_is_collected_on_its_next_wait(raised):
    ex_id, rec, out = waiting(raised)
    res = decide(raised, ex_id, ANA)               # say send_task_success failed: the token timed out
    again = approvals_repo.request(raised, exception_id=ex_id, proposal_record_id=rec["id"], task_token="tok-9",
                                   execution_name=f"approval-{ex_id}-{rec['id']}", now=LATER)
    assert again == {"decided": res["output"]}
    pending_again = approvals_repo.request(raised, exception_id=ex_id, proposal_record_id=rec["id"],
                                           task_token="tok-9", execution_name="approval-other", now=LATER)
    assert "closed" in pending_again


def test_a_new_token_for_the_same_wait_replaces_the_old_one(raised):
    ex_id, rec, out = waiting(raised)
    again = approvals_repo.request(raised, exception_id=ex_id, proposal_record_id=rec["id"], task_token="tok-2",
                                   execution_name=f"approval-{ex_id}-{rec['id']}", now=LATER)
    assert again == {"waiting": True, "approvalId": out["approvalId"], "requiredRole": "ap_clerk"}
    assert approvals_repo.latest_approval(raised, ex_id)["task_token"] == "tok-2"
    assert len(approvals_repo.approvals(raised, ex_id)) == 1


def test_nothing_to_approve_when_a_person_already_resolved_it(raised):
    ex_id = short_id(raised)
    rec = propose(raised, ex_id)
    exceptions_repo.act(raised, ex_id, lifecycle.Event("resolve", note="Credit already agreed by email",
                                                       resolution="accepted_variance",
                                                       details={"amount_minor": 11000, "currency": "USD"}),
                        ANA, LATER)
    out = approvals_repo.request(raised, exception_id=ex_id, proposal_record_id=rec["id"], task_token="tok",
                                 execution_name="x", now=LATER)
    assert "the exception is resolved" in out["closed"]
    assert approvals_repo.approvals(raised, ex_id) == []


def test_the_database_refuses_a_decision_that_skips_a_person(raised):
    ex_id, rec, out = waiting(raised)
    a = out["approvalId"]
    with pytest.raises(DatabaseError, match="approval_one_pending"):
        raised.execute("""INSERT INTO ops.approval (exception_id, proposal_record_id, required_role, requested_by,
                          reason, execution_name) VALUES (:e, :p, 'ap_clerk', 'agent:triage', 'twice', 'x')""", {"e": ex_id, "p": rec["id"]})
    with pytest.raises(DatabaseError, match="approval_decided_by_a_person"):
        raised.execute("""UPDATE ops.approval SET status = 'approved', decided_by = 'agent:triage', decided_at = now(),
                          decision_record_id = :p, packet_hash = repeat('a', 64) WHERE id = :i""",
                       {"i": a, "p": rec["id"]})
    with pytest.raises(DatabaseError, match="approval_requester_cannot_decide"):
        raised.execute("""UPDATE ops.approval SET status = 'approved', decided_by = 'user:x', decided_at = now(),
                          decision_record_id = :p, packet_hash = repeat('a', 64), requested_by = 'user:x'
                          WHERE id = :i""", {"i": a, "p": rec["id"]})
    with pytest.raises(DatabaseError):
        raised.execute("UPDATE ops.approval SET status = 'approved' WHERE id = :i", {"i": a})
    with pytest.raises(DatabaseError, match="decision_record_person_decides"):
        triage_repo.append(raised, ex_id, "approval", triage_repo.AGENT, {"proposalRecordId": rec["id"],
                                                                           "packetHash": "x"}, [], LATER)
    with pytest.raises(DatabaseError, match="decision_record_person_decides"):
        triage_repo.append(raised, ex_id, "rejection", ANA, {"note": "no packet"}, [], LATER)
    with pytest.raises(DatabaseError, match="decision_record_edit_keeps_both"):
        triage_repo.append(raised, ex_id, "edited_approval", ANA, {"proposalRecordId": rec["id"], "packetHash": "x",
                                                                    "approved": {}}, [], LATER)

    decide(raised, ex_id, ANA)
    with pytest.raises(DatabaseError, match="final"):
        raised.execute("UPDATE ops.approval SET decided_by = 'user:someone@else' WHERE id = :i", {"i": a})
    with pytest.raises(DatabaseError):
        raised.execute("DELETE FROM ops.approval WHERE id = :i", {"i": a})
    raised.execute("UPDATE ops.approval SET resumed_at = now() WHERE id = :i", {"i": a})     # bookkeeping is fine


def test_similar_cases_show_who_decided(raised):
    ex_id, _, _ = waiting(raised)
    decide(raised, ex_id, ANA)
    other = raised.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, title, status, owner_role, supplier_code, raised_by,
            raised_at, due_at, amount_minor, currency)
        SELECT exception_key || '-again', type, stage, 'Another short line', 'open', owner_role, supplier_code,
            raised_by, raised_at, due_at, amount_minor, currency FROM ops.exception WHERE id = :i RETURNING id""", {"i": ex_id})[0]["id"]
    row = exceptions_repo.get(raised, other)
    [s] = approvals_repo.similar(raised, row, LATER)
    assert (s["ref"], s["decidedBy"], s["how"], s["sameSupplier"], s["resolution"]) == (
        f"exception:{ex_id}", ANA.id, "approval", True, "debit_note")


def test_missing_evidence_is_flagged_not_hidden(raised):
    assert approvals_repo.describe_ref(raised, "variance:99999") == {"ref": "variance:99999",
                                                                     "label": "no such record", "missing": True}
    assert approvals_repo.describe_ref(raised, "nonsense")["missing"] is True


def test_crops_point_at_the_page_and_box_of_the_cited_line_and_link_only_the_inbox_bucket(raised):
    links = []

    def presign(bucket, key):
        links.append((bucket, key))
        return f"https://signed/{key}"

    out = approvals_repo.crops(raised, ["packing_line:1/2", "variance:1", "field:1/line_items[1].quantity"], presign)
    assert {c["path"] for c in out} == {f"line_items[1].{f}" for f in approvals_repo.LINE_FIELDS
                                        if f not in ("unit_price", "amount")}
    q = next(c for c in out if c["path"] == "line_items[1].quantity")
    assert (q["documentId"], q["page"], q["value"], q["fileName"]) == (1, 1, "100", "pl_fsly_260918.pdf")
    assert set(q["box"]) == {"left", "top", "width", "height"} and all(0 <= v <= 1 for v in q["box"].values())
    assert q["url"].startswith("https://signed/documents/")
    assert all(k.startswith("documents/") for _, k in links)
    assert approvals_repo.crops(raised, ["packing_line:1/2"], None)[0]["url"] is None
    assert approvals_repo.crops(raised, ["packing_line:1/99", "nonsense"], presign) == []


# ---- the Lambdas ----------------------------------------------------------------------------------

class FakeSfn:
    class exceptions:
        class ExecutionAlreadyExists(Exception):
            pass

        class TaskTimedOut(Exception):
            pass

        class InvalidToken(Exception):
            pass

        class TaskDoesNotExist(Exception):
            pass

    def __init__(self, lost=False):
        self.calls, self.lost = [], lost

    def start_execution(self, **kw):
        self.calls.append(("start", kw))

    def send_task_success(self, **kw):
        self.calls.append(("send", kw))
        if self.lost:
            raise self.exceptions.TaskTimedOut()


def api(route, ex_id, claims, body=None):
    return {"routeKey": route, "pathParameters": {"id": str(ex_id)}, "body": json.dumps(body) if body else None,
            "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}


CLERK = {"sub": "s-ana", "email": "ana@example.com", "cognito:groups": "[ap_clerk]"}
BUYER = {"sub": "s-mei", "email": "mei@example.com", "cognito:groups": "[buyer]"}


def test_the_api_shows_the_packet_takes_the_decision_and_resumes_the_workflow(raised, monkeypatch):
    import lambdas.approvals_api.handler as h
    sfn = FakeSfn()
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_sfn", sfn)
    monkeypatch.delenv("DOCUMENT_BUCKET", raising=False)
    ex_id, _, _ = waiting(raised)
    got = h.handler(api("GET /exceptions/{id}/approval", ex_id, CLERK))
    assert got["statusCode"] == 200
    p = json.loads(got["body"])
    assert p["canDecide"] is True and "token" not in got["body"] and "tok-1" not in got["body"]
    assert h.handler(api("GET /exceptions/{id}/approval", ex_id, BUYER))["statusCode"] == 403
    assert h.handler(api("POST /exceptions/{id}/approval", ex_id, CLERK, {"decision": "approve"}))["statusCode"] == 400
    bad = h.handler(api("POST /exceptions/{id}/approval", ex_id, CLERK,
                        {"decision": "approve", "packetHash": "0" * 64, "fills": {"debit_note_ref": "DN-1"}}))
    assert bad["statusCode"] == 409 and "changed" in bad["body"]
    body = {"decision": "approve", "packetHash": p["packetHash"], "fills": {"debit_note_ref": "DN-1"}}
    ok = h.handler(api("POST /exceptions/{id}/approval", ex_id, CLERK, body))
    assert ok["statusCode"] == 200
    out = json.loads(ok["body"])
    assert (out["decision"], out["repeat"], out["workflowResumed"]) == ("approve", False, True)
    [(_, sent)] = sfn.calls
    assert sent["taskToken"] == "tok-1" and json.loads(sent["output"])["decision"] == "approve"
    again = json.loads(h.handler(api("POST /exceptions/{id}/approval", ex_id, CLERK, body))["body"])
    assert (again["repeat"], again["workflowResumed"]) == (True, True)
    assert len(sfn.calls) == 1                     # already resumed: nothing sent twice
    assert h.handler(api("POST /exceptions/{id}/approval", ex_id, CLERK, {
        "decision": "reject", "packetHash": p["packetHash"], "note": "changed my mind now"}))["statusCode"] == 409


def test_a_lost_token_still_leaves_the_decision_recorded(raised, monkeypatch):
    import lambdas.approvals_api.handler as h
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_sfn", FakeSfn(lost=True))
    ex_id, _, _ = waiting(raised)
    p = json.loads(h.handler(api("GET /exceptions/{id}/approval", ex_id, CLERK))["body"])
    out = json.loads(h.handler(api("POST /exceptions/{id}/approval", ex_id, CLERK, {
        "decision": "approve", "packetHash": p["packetHash"], "fills": {"debit_note_ref": "DN-1"}}))["body"])
    assert out["workflowResumed"] is False
    assert exceptions_repo.get(raised, ex_id)["status"] == "resolved"


def test_the_flow_lambda_waits_sends_back_old_decisions_and_says_overdue(raised, monkeypatch):
    import lambdas.approval_flow.handler as h
    sfn = FakeSfn()
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_sfn", sfn)
    ex_id = short_id(raised)
    rec = propose(raised, ex_id)
    ev = {"action": "request", "exceptionId": ex_id, "proposalRecordId": rec["id"], "token": "tok-1",
          "executionName": f"approval-{ex_id}-{rec['id']}",
          "route": {"requiredRole": None, "requestedBy": "agent:triage", "escalatedFrom": None}}
    assert h.handler(ev)["waiting"] is True and sfn.calls == []
    assert h.handler({"action": "overdue", "exceptionId": ex_id, "waitedDays": 3}) == {
        "overdue": True, "approvalId": approvals_repo.latest_approval(raised, ex_id)["id"]}
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert last["note"] == "The approval has waited 3 days for the ap clerk."
    decide(raised, ex_id, ANA)
    assert h.handler({"action": "overdue", "exceptionId": ex_id}) == {"overdue": False}
    res = h.handler({**ev, "token": "tok-2"})
    assert res["decided"]["decision"] == "approve"
    [(_, sent)] = sfn.calls
    assert sent["taskToken"] == "tok-2"
    assert approvals_repo.latest_approval(raised, ex_id)["resumed_at"] is not None
    with pytest.raises(ValueError):
        h.handler({"action": "approve", "exceptionId": ex_id})


def test_a_proposal_starts_the_approval_workflow_when_one_is_deployed(raised, monkeypatch):
    import lambdas.triage_propose.handler as h
    from tests.db.test_triage import REASON, ctx
    sfn = FakeSfn()
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_sfn", sfn)
    monkeypatch.setenv("APPROVAL_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:1:stateMachine:m")
    ex_id = short_id(raised)
    out = h.handler({"exception_id": ex_id, "resolution": "debit_note", "reasoning": REASON,
                     "evidence": ["variance:1", "match:2"], "details": {"amount_minor": 11000, "currency": "USD"}},
                    ctx("triage-propose___propose_resolution"))
    [(_, kw)] = sfn.calls
    assert kw["name"] == f"approval-{ex_id}-{out['decisionRecordId']}"
    assert exceptions_repo.get(raised, ex_id)["status"] == "proposed"      # the workflow moves it on


def test_the_inbox_cannot_approve_around_the_workflow(raised):
    ex_id, _, _ = waiting(raised)
    for action in ("approve", "reject"):
        with pytest.raises(lifecycle.Refused):
            exceptions_repo.act(raised, ex_id, lifecycle.Event(action, note="straight from the inbox",
                                                               resolution="debit_note"), CARA, LATER)
    with pytest.raises(lifecycle.Refused):
        exceptions_repo.act(raised, ex_id, lifecycle.Event("resolve", note="resolve it anyway",
                                                           resolution="accepted_variance",
                                                           details={"amount_minor": 1, "currency": "USD"}), CARA, LATER)
