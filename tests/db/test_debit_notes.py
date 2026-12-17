"""Day 13 on a real Postgres: 95 of 100 lamps, the debit note, the decision and the credit on PO-1044."""
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from db import claims_repo, matching_repo, purchasing_repo
from db.executor import DatabaseError
from db.purchasing_repo import NotFound
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_matching import billed, pass1, pass2  # noqa: F401  (fixtures)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from tests.unit.test_posting import RATES
from truemargin import purchasing
from truemargin.ledger import Side
from truemargin.matching import debit_note as dn
from truemargin.money import Money
from truemargin.posting import Event, Journal

pytest.importorskip("psycopg")

CLERK = "arn:aws:iam::111122223333:user/ap-clerk"
CONTROLLER = "arn:aws:sts::111122223333:assumed-role/truemargin-controller/kamran"
DRAFTER_ROLE = "truemargin-debit-note-role"
KEY = "PO-1042:2:quantity_short"
NOW = datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc)


class Folder:
    """S3 stand-in: a temp dir, written once per key, like put_object with IfNoneMatch."""

    def __init__(self, root: Path):
        self.root, self.writes = root, []

    def __call__(self, key: str, data: bytes) -> None:
        p = self.root / key
        if p.exists():
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self.writes.append(key)


@pytest.fixture()
def store(tmp_path):
    return Folder(tmp_path)


def match(db, po):
    return matching_repo.run(db, po, trigger="api", triggered_by=CLERK)


@pytest.fixture()
def counted(pass2):
    """Both POs counted and matched; PO-1044, the next Foshan order, is open."""
    purchasing_repo.create(pass2, purchasing.from_json(load_json("example/po_1044.json")))
    match(pass2, "PO-1042")
    match(pass2, "PO-1043")
    return pass2


def draft(db, store):
    return claims_repo.draft(db, KEY, issue_date=date(2026, 11, 25), store_pdf=store)


@pytest.fixture()
def waiting(counted, store):
    draft(counted, store)
    claims_repo.await_decision(counted, "DN-2026-0001", "token-1", now=NOW)
    return counted


class Resume:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, token, decision, output):
        if self.fail:
            raise RuntimeError("Step Functions said no")
        self.calls.append((token, decision.value, output))


def decide(db, decision, reason=None, by=CLERK, resume=None, **kw):
    return claims_repo.decide(db, "DN-2026-0001", decision, reason, by, system_roles=frozenset({DRAFTER_ROLE}),
                              resume=resume or Resume(), now=NOW + timedelta(days=1), **kw)


def exception(db):
    (r,) = db.execute("""SELECT status, owner_role, due_at, resolved_at, resolution, evidence
                         FROM ops.exception WHERE exception_key = 'match:PO-1042:2:quantity_short'""")
    r["evidence"] = r["evidence"] if isinstance(r["evidence"], dict) else json.loads(r["evidence"])
    return r


def text_of(pdf: bytes) -> str:
    import io

    from pypdf import PdfReader
    return " ".join((PdfReader(io.BytesIO(pdf)).pages[0].extract_text() or "").split())


# ---- schema ------------------------------------------------------------------------------------------

def test_migration_adds_the_note_and_credit_tables_and_three_exception_columns(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'matching'")}
    assert {"matching.debit_note", "matching.supplier_credit", "matching.note_counter", "matching.event_sent",
            "matching.supplier_credit_balance", "matching.po_payable"} <= tables
    cols = {r["c"] for r in seeded.execute("""SELECT column_name AS c FROM information_schema.columns
                                               WHERE table_schema = 'ops' AND table_name = 'exception'""")}
    assert {"due_at", "resolved_at", "resolution"} <= cols
    ops = {r["t"] for r in seeded.execute(
        "SELECT table_name AS t FROM information_schema.tables WHERE table_schema = 'ops'")}
    assert "approval_wait" not in ops                      # module 5's, day 24: the token lives on the note


# ---- drafting ------------------------------------------------------------------------------------------

def test_95_of_100_drafts_dn_2026_0001_for_110_usd_pending_a_decision(counted, store):
    out = draft(counted, store)
    assert (out["outcome"], out["noteNumber"], out["status"], out["amount"], out["quantity"]) == (
        "drafted", "DN-2026-0001", "draft", "110.00 USD", 5)
    assert out["draftPdfKey"] == claims_repo.pdf_key(out["pdfSha256"]) and store.writes == [out["draftPdfKey"]]
    n = claims_repo.note(counted, "DN-2026-0001")
    assert n["liability"]["shortPacked"] == 5 and n["liability"]["lostInTransit"] == 0
    assert "19 cartons x 5 pcs" in n["reason"] and "LY-CI-260918" in n["reason"]
    pdf = (store.root / out["draftPdfKey"]).read_bytes()
    text = text_of(pdf)
    for want in ("DEBIT NOTE", "DN-2026-0001", "DRAFT FOR APPROVAL", "Foshan", "PO-1042", "LY-CI-260918",
                 "LY-PL-260918", "241-259", "110.00", "SAY US DOLLARS ONE HUNDRED AND TEN ONLY"):
        assert want in text, want
    assert claims_repo.pdf_for(counted, "DN-2026-0001") == pdf          # deterministic: same bytes again


def test_drafting_twice_returns_the_same_note_and_numbers_do_not_skip(counted, store):
    first = draft(counted, store)
    again = draft(counted, store)
    assert again["outcome"] == "exists" and again["noteNumber"] == first["noteNumber"]
    assert counted.execute("SELECT last_seq FROM matching.note_counter WHERE year = 2026")[0]["last_seq"] == 1
    assert len(store.writes) == 1


def test_a_short_the_factory_packed_is_ours_in_transit_not_a_debit_note(counted, store):
    # Suppose the packing list had said 20 cartons x 5 = 100: the factory packed them, we lost 5 after FOB.
    counted.execute("UPDATE docs.packing_list_line SET cartons = 20 WHERE item_code = 'LY-LP-2210'")
    out = draft(counted, store)
    assert out["outcome"] == "not_supplier" and out["liability"]["lostInTransit"] == 5
    exc = exception(counted)
    assert exc["owner_role"] == "ops" and exc["evidence"]["liability"]["riskOursInTransit"] is True
    assert counted.execute("SELECT count(*) AS n FROM matching.debit_note")[0]["n"] == 0


def test_no_note_for_a_variance_that_does_not_exist(counted, store):
    with pytest.raises(NotFound):
        claims_repo.draft(counted, "PO-1042:1:quantity_short", issue_date=date(2026, 11, 25), store_pdf=store)


def test_to_draft_lists_the_lamp_short_until_it_has_a_note(counted, store):
    assert claims_repo.to_draft(counted, "PO-1042") == [KEY]
    assert claims_repo.to_draft(counted, "PO-1043") == []                 # 3 over, inside tolerance
    draft(counted, store)
    assert claims_repo.to_draft(counted, "PO-1042") == []


# ---- waiting and escalating ----------------------------------------------------------------------------

def test_waiting_keeps_the_token_on_the_note_and_gives_the_exception_a_week(waiting):
    r = waiting.execute("SELECT status, task_token FROM matching.debit_note")[0]
    assert (r["status"], r["task_token"]) == ("pending_decision", "token-1")
    assert exception(waiting)["due_at"] == str(NOW + timedelta(days=7))


def test_a_week_without_a_decision_escalates_to_the_controller(waiting):
    out = claims_repo.escalate(waiting, "DN-2026-0001", now=NOW + timedelta(days=7))
    assert out == {"noteNumber": "DN-2026-0001", "attempts": 1, "ownerRole": "controller"}
    exc = exception(waiting)
    assert exc["owner_role"] == "controller" and exc["due_at"] == str(NOW + timedelta(days=14))
    assert exc["evidence"]["escalated"]["times"] == 1
    assert claims_repo.escalate(waiting, "DN-2026-0001", now=NOW + timedelta(days=14))["attempts"] == 2


# ---- deciding --------------------------------------------------------------------------------------------

def test_approving_credit_resolves_the_exception_and_resumes_the_workflow(waiting):
    resume = Resume()
    out = decide(waiting, "approve_credit", resume=resume)
    assert (out["status"], out["settlement"], out["decidedBy"]) == ("approved", "credit_next_po", CLERK)
    ((token, decision, output),) = resume.calls
    assert (token, decision, output["noteNumber"]) == ("token-1", "approve_credit", "DN-2026-0001")
    exc = exception(waiting)
    assert exc["status"] == "resolved" and exc["resolved_at"] == str(NOW + timedelta(days=1))
    assert exc["resolution"] == ("Debit note DN-2026-0001 approved: 110.00 USD credit against the next FSLY PO "
                                 f"({CLERK})")
    assert waiting.execute("SELECT task_token FROM matching.debit_note")[0]["task_token"] is None


def test_the_drafter_cannot_approve_and_nobody_approves_twice(waiting):
    with pytest.raises(dn.NotAllowed):
        decide(waiting, "approve_credit", by=dn.SYSTEM)
    with pytest.raises(dn.NotAllowed):                               # the workflow's own role
        decide(waiting, "approve_credit", by=f"arn:aws:sts::111122223333:assumed-role/{DRAFTER_ROLE}/x")
    with pytest.raises(dn.NotAllowed):                               # not a person's ARN
        decide(waiting, "approve_credit", by="someone")
    decide(waiting, "approve_credit")
    with pytest.raises(dn.NotAllowed, match="already decided"):
        decide(waiting, "approve_refund", by=CONTROLLER)


def test_the_database_refuses_a_note_decided_by_its_drafter(waiting):
    with pytest.raises(DatabaseError):
        waiting.execute("""UPDATE matching.debit_note SET status = 'approved', decision = 'approve_credit',
                           settlement = 'credit_next_po', decided_by = drafted_by, decided_at = now(),
                           task_token = NULL""")


def test_a_rejection_needs_a_reason(waiting):
    with pytest.raises(dn.Invalid):
        decide(waiting, "reject", reason="no")
    out = decide(waiting, "reject", reason="Factory sent the 5 lamps with PO-1044")
    assert out["status"] == "rejected"
    assert "rejected: Factory sent the 5 lamps" in exception(waiting)["resolution"]
    ev = claims_repo.rejected(waiting, "DN-2026-0001", on=date(2026, 11, 26))["event"]
    assert ev["detailType"] == "Supplier Claim Rejected" and ev["detail"]["amount"] == "110.00"


def test_if_the_workflow_cannot_be_resumed_nothing_is_recorded(waiting):
    with pytest.raises(RuntimeError):
        decide(waiting, "approve_credit", resume=Resume(fail=True))
    r = waiting.execute("SELECT status, decided_by, task_token FROM matching.debit_note")[0]
    assert (r["status"], r["decided_by"], r["task_token"]) == ("pending_decision", None, "token-1")
    assert exception(waiting)["status"] == "open"


def test_a_decision_on_a_note_not_waiting_is_refused(counted, store):
    draft(counted, store)
    with pytest.raises(dn.NotAllowed, match="not waiting"):
        decide(counted, "approve_credit")


# ---- settling: the credit lands on PO-1044 -------------------------------------------------------------

def test_approved_credit_comes_off_po_1044(waiting, store):
    assert claims_repo.po_payable(waiting, "PO-1044")["payable"] == "4,010.00 USD"
    decide(waiting, "approve_credit")
    out = claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    assert (out["outcome"], out["appliedTo"], out["balance"]) == ("applied", "PO-1044", "0.00 USD")
    assert claims_repo.po_payable(waiting, "PO-1044") == {
        "poNumber": "PO-1044", "currency": "USD", "total": "4,010.00 USD", "credits": "110.00 USD",
        "payable": "3,900.00 USD"}
    ev = out["event"]
    assert ev["detailType"] == "Supplier Credit Applied"
    assert ev["detail"] == {"event_id": "DN-2026-0001:applied:PO-1044", "note_number": "DN-2026-0001",
                            "supplier_code": "FSLY", "currency": "USD", "amount": "110.00",
                            "shipment_ref": "SHP-1042", "from_po_number": "PO-1042", "po_number": "PO-1044",
                            "applied_on": "2026-11-26"}
    n = claims_repo.note(waiting, "DN-2026-0001")
    assert n["status"] == "applied" and [c["kind"] for c in n["credit"]] == ["raised", "applied"]
    issued = text_of((store.root / n["issuedPdfKey"]).read_bytes())
    assert "DRAFT FOR APPROVAL" not in issued and "PO-1044" in issued
    assert claims_repo.supplier_credit(waiting, "FSLY")["balances"] == [
        {"currency": "USD", "raised": "110.00 USD", "applied": "110.00 USD", "refunded": "0.00 USD",
         "balance": "0.00 USD"}]


def test_settling_again_changes_nothing(waiting, store):
    decide(waiting, "approve_credit")
    first = claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    again = claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    assert again["appliedTo"] == first["appliedTo"] and again["balance"] == "0.00 USD"
    assert waiting.execute("SELECT count(*) AS n FROM matching.supplier_credit")[0]["n"] == 2
    assert claims_repo.po_payable(waiting, "PO-1044")["payable"] == "3,900.00 USD"


def test_double_application_is_refused(waiting, store):
    decide(waiting, "approve_credit")
    claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    with pytest.raises(dn.NotAllowed, match="already applied"):
        claims_repo.apply_credit(waiting, "DN-2026-0001", "PO-1044", by=CLERK)
    with pytest.raises(DatabaseError):                               # nothing left to apply anywhere
        claims_repo.apply_credit(waiting, "DN-2026-0001", "PO-1042", by=CLERK, amount=Money(1, "USD"))


def test_with_no_open_po_the_credit_waits_on_the_balance_then_applies(waiting, store):
    waiting.execute("UPDATE purchasing.purchase_order SET status = 'cancelled' WHERE po_number = 'PO-1044'")
    decide(waiting, "approve_credit")
    out = claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    assert (out["outcome"], out["appliedTo"], out["balance"], out.get("event")) == (
        "credit_waiting", None, "110.00 USD", None)
    assert claims_repo.note(waiting, "DN-2026-0001")["status"] == "approved"
    waiting.execute("UPDATE purchasing.purchase_order SET status = 'issued' WHERE po_number = 'PO-1044'")
    half = claims_repo.apply_credit(waiting, "DN-2026-0001", "PO-1044", by=CLERK, amount=Money(6000, "USD"))
    assert half["left"] == "50.00 USD"
    assert claims_repo.balance(waiting, "FSLY", "USD") == "50.00 USD"


def test_the_ledger_refuses_overdrawing_and_editing(waiting, store):
    decide(waiting, "approve_credit")
    claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    nid = waiting.execute("SELECT id FROM matching.debit_note")[0]["id"]
    with pytest.raises(DatabaseError):
        waiting.execute("""INSERT INTO matching.supplier_credit (entry_key, debit_note_id, supplier_code, currency,
                           kind, amount_minor, reference, recorded_by)
                           VALUES ('x', :id, 'FSLY', 'USD', 'refunded', 1, 'TT', 'me')""", {"id": nid})
    with pytest.raises(DatabaseError):
        waiting.execute("UPDATE matching.supplier_credit SET amount_minor = 1")
    with pytest.raises(DatabaseError):
        waiting.execute("DELETE FROM matching.supplier_credit")
    with pytest.raises(DatabaseError):
        waiting.execute("DELETE FROM matching.debit_note")
    with pytest.raises(DatabaseError):                               # status only moves forward
        waiting.execute("UPDATE matching.debit_note SET status = 'pending_decision', applied_at = NULL")


def test_a_credit_cannot_go_on_another_suppliers_po_or_the_short_po(waiting, store):
    waiting.execute("UPDATE purchasing.purchase_order SET status = 'cancelled' WHERE po_number = 'PO-1044'")
    decide(waiting, "approve_credit")
    claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    for po in ("PO-1043", "PO-1042", "PO-1044"):         # Dongguan's, the short PO itself, a cancelled PO
        with pytest.raises(DatabaseError):
            claims_repo.apply_credit(waiting, "DN-2026-0001", po, by=CLERK)
    assert claims_repo.balance(waiting, "FSLY", "USD") == "110.00 USD"


def test_a_refund_waits_for_the_tt_then_uses_the_credit_up(waiting, store):
    decide(waiting, "approve_refund")
    out = claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    assert (out["outcome"], out["balance"]) == ("refund_requested", "110.00 USD")
    assert out["event"]["detailType"] == "Supplier Refund Approved"
    assert claims_repo.po_payable(waiting, "PO-1044")["payable"] == "4,010.00 USD"     # no PO touched
    with pytest.raises(dn.NotAllowed):
        claims_repo.apply_credit(waiting, "DN-2026-0001", "PO-1044", by=CLERK)
    left = claims_repo.record_refund(waiting, "DN-2026-0001", Money(11000, "USD"), "TT-FSLY-1203", by=CLERK)
    assert left["left"] == "0.00 USD"
    assert claims_repo.note(waiting, "DN-2026-0001")["status"] == "applied"
    with pytest.raises(DatabaseError):
        claims_repo.record_refund(waiting, "DN-2026-0001", Money(100, "USD"), "TT-again", by=CLERK)


def test_only_an_approved_note_is_settled(waiting, store):
    with pytest.raises(dn.NotAllowed):
        claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    decide(waiting, "reject", reason="Factory sent the 5 lamps with PO-1044")
    with pytest.raises(dn.NotAllowed):
        claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))


# ---- the ledger link ----------------------------------------------------------------------------------

def test_goods_received_waits_until_every_po_in_the_shipment_is_matched(pass2):
    matching_repo.run(pass2, "PO-1042", trigger="api", triggered_by=CLERK)
    detail, why = claims_repo.goods_received(pass2, "SHP-1042")
    assert detail is None and why == "PO-1043 has not been matched"


def test_goods_received_for_shp_1042_claims_110_for_the_lamps(counted):
    detail, why = claims_repo.goods_received(counted, "SHP-1042")
    assert why == "ready"
    assert detail == {"event_id": "receipt:SHP-1042", "shipment_ref": "SHP-1042", "received_on": "2026-11-25",
                      "short": [{"po_number": "PO-1042", "supplier_code": "FSLY", "sku": "LAMP-CER-SAGE",
                                 "quantity": 5, "claim_amount": "110.00"}]}
    assert claims_repo.sent_before(counted, claims_repo.GOODS_RECEIVED, detail) == "new"
    claims_repo.mark_sent(counted, claims_repo.GOODS_RECEIVED, detail)
    assert claims_repo.sent_before(counted, claims_repo.GOODS_RECEIVED, detail) == "same"
    assert claims_repo.sent_before(counted, claims_repo.GOODS_RECEIVED, {**detail, "short": []}) == "changed"


def test_day_17_posts_our_goods_received_with_the_lamp_claim_on_1320(counted):
    """Our detail, fed to module 4's posting rules in place of its fixture's Goods Received."""
    detail, _ = claims_repo.goods_received(counted, "SHP-1042")
    journal = Journal(rates=RATES)
    for raw in load_json("ledger/shp_1042_events.json")["events"]:
        if raw["detail-type"] == "Goods Received":
            raw = {**raw, "detail": detail}
        journal.post(Event.from_eventbridge(raw))
    (gr,) = [e for e in journal.entries if e.key == "event:receipt:SHP-1042"]
    claims = [ln for ln in gr.lines if ln.account == "1320"]
    assert [(ln.side, ln.amount) for ln in claims] == [(Side.DEBIT, Money(11000, "USD"))]


# ---- the ledger never goes negative (Hypothesis, on the real tables) --------------------------------------

@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.tuples(st.sampled_from(["apply", "refund"]), st.integers(1, 15000)), max_size=6))
def test_credit_entries_never_overdraw_and_always_sum_to_the_credit(waiting, store, ops):
    try:
        _credit_sequence(waiting, store, ops)
    except _Undo:
        pass


class _Undo(Exception):
    """Raised at the end of each example so its transaction rolls back."""


def _credit_sequence(waiting, store, ops):
    with waiting.transaction() as tx:          # each example rolls back to the waiting state
        tx.execute("UPDATE purchasing.purchase_order SET status = 'cancelled' WHERE po_number = 'PO-1044'")
        if not tx.execute("SELECT 1 FROM matching.debit_note WHERE decided_by IS NOT NULL"):
            claims_repo.decide(tx, "DN-2026-0001", "approve_credit", None, CLERK, resume=Resume(), now=NOW)
            claims_repo.settle(tx, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
        tx.execute("UPDATE purchasing.purchase_order SET status = 'issued' WHERE po_number = 'PO-1044'")
        for i, (kind, amt) in enumerate(ops):
            try:
                with tx.transaction() as sp:
                    sp.execute("""INSERT INTO matching.supplier_credit (entry_key, debit_note_id, supplier_code,
                                  currency, kind, amount_minor, po_number, reference, recorded_by)
                                  SELECT :k, id, 'FSLY', 'USD', :kind, :a, :po, :ref, 'h' FROM matching.debit_note""",
                               {"k": f"h{i}", "kind": "applied" if kind == "apply" else "refunded", "a": amt,
                                "po": "PO-1044" if kind == "apply" else None,
                                "ref": "" if kind == "apply" else f"TT{i}"})
            except DatabaseError:
                pass
            r = tx.execute("""SELECT raised_minor, applied_minor, refunded_minor, balance_minor
                              FROM matching.supplier_credit_balance""")[0]
            assert r["balance_minor"] >= 0
            assert r["raised_minor"] == r["applied_minor"] + r["refunded_minor"] + r["balance_minor"] == 11000
        raise _Undo


# ---- the Lambdas, with AWS faked ------------------------------------------------------------------------

class FakeS3:
    from botocore.exceptions import ClientError

    class exceptions:
        from botocore.exceptions import ClientError

    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType, IfNoneMatch):
        if Key in self.objects:
            raise self.ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://s3.example/{Params['Key']}?expires={ExpiresIn}"


@pytest.fixture()
def aws(monkeypatch):
    from tests.support import aws_fakes
    fakes = {"sfn": aws_fakes.StepFunctions(), "events": aws_fakes.Events(), "s3": FakeS3()}
    monkeypatch.setenv("NOTES_BUCKET", "truemargin-debit-notes-test")
    monkeypatch.setenv("SYSTEM_ROLES", DRAFTER_ROLE)
    monkeypatch.setenv("DEBIT_NOTE_MACHINE_ARN", "arn:aws:states:us-east-1:111122223333:stateMachine:dn")
    return fakes


@pytest.fixture()
def step(counted, aws, monkeypatch):
    import lambdas.debit_note.handler as h
    monkeypatch.setattr(h, "_db", counted)
    monkeypatch.setattr(h, "_s3", aws["s3"])
    return h


@pytest.fixture()
def api(counted, aws, monkeypatch):
    import lambdas.debit_note_api.handler as h
    monkeypatch.setattr(h, "_db", counted)
    monkeypatch.setattr(h, "_sfn", aws["sfn"])
    monkeypatch.setattr(h, "_s3", aws["s3"])
    return h


def call(h, route, note="DN-2026-0001", body=None, arn=CLERK, raw=None):
    ev = {"routeKey": route, "pathParameters": {"noteNumber": note, "supplierCode": "fsly"},
          "requestContext": {"authorizer": {"iam": {"userArn": arn}}},
          "body": raw if raw is not None else json.dumps(body or {})}
    out = h.handler(ev)
    return out["statusCode"], json.loads(out["body"])


DECIDE = "POST /debit-notes/{noteNumber}/decision"


def test_the_match_starts_one_drafting_per_short_and_puts_goods_received_once(counted, aws, monkeypatch):
    import lambdas.match.handler as h
    monkeypatch.setattr(h, "_sfn", aws["sfn"])
    monkeypatch.setattr(h, "_events", aws["events"])
    first = h.follow_up(counted, "PO-1042")
    assert first == {"debitNotesStarted": [KEY], "goodsReceived": "new"}
    (started,) = aws["sfn"].started
    assert started["name"] == "dn-PO-1042-2-quantity_short"
    assert json.loads(started["input"]) == {"varianceKey": KEY}
    (entry,) = aws["events"].entries
    assert (entry["Source"], entry["DetailType"]) == ("truemargin", "Goods Received")
    assert json.loads(entry["Detail"])["short"][0]["claim_amount"] == "110.00"
    again = h.follow_up(counted, "PO-1043")                  # same shipment, from the other PO's match
    assert again == {"debitNotesStarted": [], "goodsReceived": "same"}
    assert h.follow_up(counted, "PO-1042")["debitNotesStarted"] == []     # the name is taken: refused
    assert len(aws["events"].entries) == 1 and len(aws["sfn"].started) == 1


def test_the_workflow_steps_draft_store_once_and_wait(step, aws, counted):
    out = step.handler({"action": "draft", "varianceKey": KEY})
    assert out["outcome"] == "drafted" and list(aws["s3"].objects) == [out["draftPdfKey"]]
    step.store_pdf(out["draftPdfKey"], b"%PDF")              # a retry: already there, not an error
    assert aws["s3"].objects[out["draftPdfKey"]].startswith(b"%PDF-1.4")
    assert step.handler({"action": "await", "noteNumber": "DN-2026-0001", "token": "t1"})["status"] == \
        "pending_decision"
    assert step.handler({"action": "escalate", "noteNumber": "DN-2026-0001"})["attempts"] == 1
    with pytest.raises(ValueError):
        step.handler({"action": "approve"})                   # the workflow cannot decide


def test_the_api_approves_with_the_callers_arn_and_resumes_the_workflow(api, aws, waiting):
    code, body = call(api, DECIDE, body={"decision": "approve_credit", "decidedBy": "someone-else"})
    assert code == 200 and body["decidedBy"] == CLERK and body["status"] == "approved"
    (sent,) = aws["sfn"].successes
    assert sent["taskToken"] == "token-1" and json.loads(sent["output"])["settlement"] == "credit_next_po"
    assert call(api, DECIDE, body={"decision": "approve_credit"}, arn=CONTROLLER)[0] == 403
    code, body = call(api, "GET /debit-notes/{noteNumber}")
    assert code == 200 and body["status"] == "approved" and body["draftPdfUrl"].endswith("?expires=900")
    assert body["issuedPdfUrl"] is None


def test_the_api_rejects_with_send_task_failure(api, aws, waiting):
    code, _ = call(api, DECIDE, body={"decision": "reject", "reason": "Factory sent the 5 with PO-1044"},
                   arn=CONTROLLER)
    assert code == 200
    (failed,) = aws["sfn"].failures
    assert failed["error"] == "DebitNoteRejected" and CONTROLLER in failed["cause"]


@pytest.mark.parametrize("body,arn,code", [
    ({"decision": "approve_credit"}, dn.SYSTEM, 403),
    ({"decision": "approve_credit"}, f"arn:aws:sts::111122223333:assumed-role/{DRAFTER_ROLE}/s", 403),
    ({"decision": "approve_credit"}, "", 403),
    ({"decision": "reject", "reason": "no"}, CLERK, 400),
    ({"decision": "maybe"}, CLERK, 400),
])
def test_the_api_refuses_bad_deciders_and_bad_requests(api, aws, waiting, body, arn, code):
    assert call(api, DECIDE, body=body, arn=arn)[0] == code
    assert aws["sfn"].successes == aws["sfn"].failures == []


def test_the_api_answers_404_400_and_reads_the_supplier_credit(api, waiting):
    assert call(api, "GET /debit-notes/{noteNumber}", note="DN-2026-0099")[0] == 404
    assert call(api, DECIDE, raw="{not json")[0] == 400
    code, body = call(api, "GET /suppliers/{supplierCode}/credit")
    assert code == 200 and body == {"supplierCode": "FSLY", "balances": []}


def test_if_the_wait_already_timed_out_the_decision_is_not_recorded(api, aws, waiting):
    aws["sfn"].fail_resume = "TaskTimedOut"
    code, body = call(api, DECIDE, body={"decision": "approve_credit"})
    assert code == 409 and "escalated" in body["errors"][0]
    assert claims_repo.note(waiting, "DN-2026-0001")["status"] == "pending_decision"


# ---- the example PDFs in docs/examples are what the code makes ---------------------------------------------

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "shipment-1042"


def test_the_example_debit_notes_in_docs_are_what_the_code_renders(waiting, store, monkeypatch):
    """Set REGENERATE_EXAMPLES=1 to write them again after a deliberate layout change."""
    import os
    decide(waiting, "approve_credit")
    claims_repo.settle(waiting, "DN-2026-0001", store_pdf=store, on=date(2026, 11, 26))
    made = {"dn-2026-0001-draft.pdf": claims_repo.pdf_for(waiting, "DN-2026-0001"),
            "dn-2026-0001-issued.pdf": claims_repo.pdf_for(waiting, "DN-2026-0001", issued=True)}
    for name, data in made.items():
        if os.environ.get("REGENERATE_EXAMPLES"):
            (EXAMPLES / name).write_bytes(data)
        assert (EXAMPLES / name).read_bytes() == data, name
