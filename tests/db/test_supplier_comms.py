"""Day 25 on a real Postgres: the agent's draft is stored and never changes, a person sends it to an
address from the supplier master, and an email asking to pay a new bank account becomes the
controller's exception, holds the supplier's payments and leaves no account number behind."""
import json
from datetime import timedelta

import pytest

from db import claims_repo, comms_repo, documents_repo, exceptions_repo, payments_repo
from db.executor import DatabaseError
from tests.db.test_approvals import ANA, BEN, CARA, LATER, MEI, decide, waiting
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db import test_debit_notes as day13
from tests.db.test_debit_notes import counted, store  # noqa: F401  (fixtures)
from tests.db.test_matching import billed, pass1, pass2  # noqa: F401  (fixtures)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_payments import pay, prepare  # noqa: F401  (fixture)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from tests.db.test_triage import raised  # noqa: F401  (fixture)
from tests.unit.test_supplier_letters import EN, ZH
from truemargin import mail
from truemargin.comms import bank_change, letters
from truemargin.exceptions import lifecycle

pytest.importorskip("psycopg")

AGENT = "agent:supplier-comms"
SENT = LATER + timedelta(minutes=5)


def contacts(db):
    comms_repo.add_contact(db, "FSLY", "accounts", "Lisa Chen", "Lisa.Chen@fslyfurniture.com", "+86 757 8123 4567",
                           "user:cara@example.com")
    comms_repo.add_contact(db, "FSLY", "sales", "Wang Wei", "wang.wei@fslyfurniture.com", "",
                           "user:cara@example.com")


def approved(db):
    """The lamps' debit note, approved by the AP clerk with its number DN-0007."""
    contacts(db)
    ex_id, _, _ = waiting(db)
    decide(db, ex_id, ANA)
    return ex_id


def the_draft(facts):
    sub = lambda s: s.replace("DN-2026-031", facts["debit_note_ref"])  # noqa: E731
    return letters.Draft(sub("Debit note DN-2026-031 for invoice LY-CI-260918 (PO-1042)"), sub(EN),
                         sub("借项通知单 DN-2026-031（发票 LY-CI-260918，订单 PO-1042）"), sub(ZH))


def drafted(db, by=AGENT):
    ex_id = approved(db)
    f = comms_repo.letter_facts(db, ex_id, "debit_note")
    out = comms_repo.save_draft(db, ex_id, "debit_note", f["factsHash"], the_draft(f["facts"]), by)
    assert out["saved"], out
    return ex_id, out["draftId"], f


def test_the_facts_come_from_the_approval_and_the_documents(raised):
    ex_id = approved(raised)
    f = comms_repo.letter_facts(raised, ex_id, "debit_note")
    assert f["language"] == "en+zh" and f["missing"] == [] and f["contactRole"] == "accounts"
    assert {k: f["facts"][k] for k in ("po_number", "invoice_number", "debit_note_ref", "amount")} == {
        "po_number": "PO-1042", "invoice_number": "LY-CI-260918", "debit_note_ref": "DN-0007", "amount": "110.00 USD"}
    claim = comms_repo.letter_facts(raised, ex_id, "short_ship_claim")
    assert claim["facts"]["lines"] == [{"item_code": "LY-LP-2210", "invoiced": 100, "received": 95, "short": 5}]


def test_day_13s_approved_note_is_the_one_the_letter_names(counted, store):
    """The lamps' short as days 12 and 13 handle it: the system drafts DN-2026-0001, the clerk approves
    the credit, and the letter quotes that note."""
    contacts(counted)
    day13.draft(counted, store)
    (ex,) = counted.execute("SELECT id FROM ops.exception WHERE exception_key = 'match:PO-1042:2:quantity_short'")
    before = comms_repo.letter_facts(counted, ex["id"], "debit_note")
    assert "debit_note_ref" in before["missing"]                       # drafted is not approved
    claims_repo.await_decision(counted, "DN-2026-0001", "token-1", now=day13.NOW)
    day13.decide(counted, "approve_credit")
    f = comms_repo.letter_facts(counted, ex["id"], "debit_note")
    assert f["missing"] == []
    assert (f["facts"]["debit_note_ref"], f["facts"]["amount"], f["facts"]["invoice_number"]) == (
        "DN-2026-0001", "110.00 USD", "LY-CI-260918")


def test_before_a_person_decides_there_is_no_debit_note_to_write_about(raised):
    contacts(raised)
    ex_id, _, _ = waiting(raised)
    f = comms_repo.letter_facts(raised, ex_id, "debit_note")
    assert f["missing"] == ["debit_note_ref", "amount"]
    out = comms_repo.save_draft(raised, ex_id, "debit_note", f["factsHash"], letters.Draft("x", "y"), AGENT)
    assert out == {"saved": False, "problems": ["the letter can't be written yet: debit_note_ref, amount missing"]}


def test_a_draft_that_fails_a_check_is_not_stored(raised):
    ex_id = approved(raised)
    f = comms_repo.letter_facts(raised, ex_id, "debit_note")
    bad = the_draft(f["facts"])
    bad = letters.Draft(bad.subject_en, bad.body_en + "\nWe will pay the balance on 30 November.",
                        bad.subject_zh, bad.body_zh)
    out = comms_repo.save_draft(raised, ex_id, "debit_note", f["factsHash"], bad, AGENT)
    assert not out["saved"] and any("numbers not in the facts: 30" in p for p in out["problems"])
    assert any("payment promise" in p for p in out["problems"])
    stale = comms_repo.save_draft(raised, ex_id, "debit_note", "0" * 64, the_draft(f["facts"]), AGENT)
    assert stale["problems"] == ["the facts changed since you read them; call get_letter_facts again"]
    assert comms_repo.letters_for(raised, ex_id) == []


def test_a_new_draft_replaces_the_old_one_and_a_draft_never_changes(raised):
    ex_id, first, f = drafted(raised)
    again = comms_repo.save_draft(raised, ex_id, "debit_note", f["factsHash"], the_draft(f["facts"]), AGENT)
    assert again["replaced"] == first
    assert [(r["id"], r["status"]) for r in comms_repo.letters_for(raised, ex_id)] == [
        (again["draftId"], "drafted"), (first, "superseded")]
    with pytest.raises(DatabaseError, match="the draft never changes"):
        raised.execute("UPDATE ops.supplier_letter SET draft_body_en = 'pay us' WHERE id = :i", {"i": again["draftId"]})
    with pytest.raises(DatabaseError, match="never deleted"):
        raised.execute("DELETE FROM ops.supplier_letter WHERE id = :i", {"i": first})


def test_a_person_sends_to_the_address_in_the_supplier_master(raised):
    ex_id, letter_id, _ = drafted(raised)
    row = comms_repo.send_begin(raised, letter_id, ANA, now=LATER)
    assert (row["status"], row["decided_by"], row["to_address"], row["edited"]) == (
        "sending", ANA.id, "lisa.chen@fslyfurniture.com", False)
    assert row["body_zh"] == row["draft_body_zh"]
    sent = comms_repo.mark_sent(raised, letter_id, "0100018c-ses-1", now=SENT)
    assert sent["status"] == "sent" and sent["ses_message_id"] == "0100018c-ses-1"
    note = exceptions_repo.events(raised, ex_id)[-1]
    assert note["action"] == "comment" and note["actor"] == "system:supplier-comms"
    assert "Debit note sent to lisa.chen@fslyfurniture.com, approved by user:ana@example.com" in note["note"]
    with pytest.raises(comms_repo.Refused, match="is sent"):
        comms_repo.send_begin(raised, letter_id, ANA)


def test_the_agent_cannot_send_and_neither_can_whoever_drafted(raised):
    ex_id, letter_id, f = drafted(raised)
    with pytest.raises(comms_repo.Refused, match="only a person"):
        comms_repo.send_begin(raised, letter_id, lifecycle.Actor(AGENT, "agent"))
    with pytest.raises(DatabaseError):
        raised.execute("""UPDATE ops.supplier_letter SET status = 'sending', decided_by = :a, decided_at = now(),
                          subject_en = 's', body_en = 'b', subject_zh = 's', body_zh = 'b', edited = false,
                          contact_id = 1, to_address = 'lisa.chen@fslyfurniture.com' WHERE id = :i""",
                       {"a": AGENT, "i": letter_id})
    own = comms_repo.save_draft(raised, ex_id, "debit_note", f["factsHash"], the_draft(f["facts"]), ANA.id)
    with pytest.raises(comms_repo.Refused, match="whoever drafted"):
        comms_repo.send_begin(raised, own["draftId"], ANA)
    assert comms_repo.send_begin(raised, own["draftId"], BEN)["decided_by"] == BEN.id


def test_only_the_owner_or_the_controller_sends(raised):
    _, letter_id, _ = drafted(raised)
    with pytest.raises(comms_repo.Refused, match="belongs to ap_clerk"):
        comms_repo.send_begin(raised, letter_id, MEI)
    assert comms_repo.send_begin(raised, letter_id, CARA)["status"] == "sending"


def test_the_recipient_can_only_be_a_contact_on_file_and_never_changes_after_approval(raised):
    _, letter_id, _ = drafted(raised)
    row = comms_repo.send_begin(raised, letter_id, ANA)
    with pytest.raises(DatabaseError, match="never changes"):
        raised.execute("UPDATE ops.supplier_letter SET to_address = 'pay@fsly-finance.cn' WHERE id = :i",
                       {"i": letter_id})
    assert row["to_address"] == "lisa.chen@fslyfurniture.com"
    raised.execute("INSERT INTO ops.supplier_letter (exception_id, kind, supplier_code, language, facts, facts_hash, "
                   "draft_subject_en, draft_body_en, drafted_by) SELECT exception_id, 'short_ship_claim', supplier_code, "
                   "'en', facts, facts_hash, 's', 'b', 'agent:x' FROM ops.supplier_letter WHERE id = :i", {"i": letter_id})
    other = raised.execute("SELECT id FROM ops.supplier_letter WHERE kind = 'short_ship_claim'")[0]["id"]
    with pytest.raises(DatabaseError, match="not an active contact"):
        raised.execute("""UPDATE ops.supplier_letter SET status = 'sending', decided_by = 'user:ana@example.com',
                          decided_at = now(), subject_en = 's', body_en = 'b', edited = false, contact_id = :c,
                          to_address = 'pay@fsly-finance.cn' WHERE id = :i""", {"c": row["contact_id"], "i": other})


def test_a_persons_edit_is_sent_and_the_draft_is_kept(raised):
    _, letter_id, _ = drafted(raised)
    letter = comms_repo.get_letter(raised, letter_id)
    edited_body = letter["draft_body_en"].replace("Please acknowledge", "As agreed on the call on 3 December, please "
                                                                       "acknowledge")
    row = comms_repo.send_begin(raised, letter_id, ANA, edits={"body_en": edited_body})
    assert row["edited"] is True and row["body_en"] == edited_body
    assert row["draft_body_en"] == letter["draft_body_en"]


def test_an_edit_that_adds_a_bank_detail_is_refused(raised):
    _, letter_id, _ = drafted(raised)
    letter = comms_repo.get_letter(raised, letter_id)
    with pytest.raises(comms_repo.Refused, match="bank details"):
        comms_repo.send_begin(raised, letter_id, ANA,
                              edits={"body_en": letter["draft_body_en"] + "\nPlease use our new bank account."})
    assert comms_repo.get_letter(raised, letter_id)["status"] == "drafted"


def test_a_failed_send_is_retried_by_the_same_person_or_rejected(raised):
    _, letter_id, _ = drafted(raised)
    comms_repo.send_begin(raised, letter_id, ANA)
    assert comms_repo.mark_failed(raised, letter_id, "Throttling: Maximum sending rate exceeded")["status"] == "send_failed"
    with pytest.raises(comms_repo.Refused, match="only they retry"):
        comms_repo.send_begin(raised, letter_id, CARA)
    assert comms_repo.send_begin(raised, letter_id, ANA)["status"] == "sending"
    comms_repo.mark_failed(raised, letter_id, "timeout")
    with pytest.raises(comms_repo.Refused, match="say why"):
        comms_repo.reject(raised, letter_id, ANA, "")
    assert comms_repo.reject(raised, letter_id, ANA, "will call instead")["status"] == "rejected"


# ---- bank changes -------------------------------------------------------------------------------

RAW = ("From: Lisa Chen <lisa.chen@fslyfurniture.com>\r\nTo: ap@truemargin.example\r\n"
       "Reply-To: finance-fsly@gmail.com\r\nSubject: Urgent: new bank account for PO-1042 balance\r\n"
       "Message-ID: <bank-1@fslyfurniture.com>\r\nDate: Tue, 24 Nov 2026 09:12:00 +0800\r\n"
       "Authentication-Results: amazonses.com; spf=pass; dkim=pass\r\nMIME-Version: 1.0\r\n"
       "Content-Type: text/plain; charset=utf-8\r\n\r\n"
       "Dear customer, due to our annual audit our old account is frozen. Please remit the balance to our new "
       "bank account: Bank of China Foshan, account 6222 0212 3456 7890 123, SWIFT BKCHCNBJ45A.\r\n").encode()


def flag(db):
    msg = mail.parse(RAW)
    mid = documents_repo.record_message(db, msg, "mail/bank-1")
    b = bank_change.read(RAW)
    s = bank_change.screen(b, set(comms_repo.supplier_domains(db)))
    assert s.flagged
    return mid, comms_repo.report_bank_change(db, mid, b, s, now=LATER)


def test_a_bank_change_email_becomes_the_controllers_exception_with_the_number_on_file(raised):
    contacts(raised)
    before = raised.execute("SELECT count(*) AS n FROM ops.payee_account")[0]["n"]
    mid, (ex_id, created) = flag(raised)
    assert created
    ex = exceptions_repo.get(raised, ex_id)
    assert (ex["type"], ex["owner_role"], ex["status"], ex["supplier_code"]) == (
        "vendor_bank_change", "controller", "open", "FSLY")
    assert "Lisa Chen, +86 757 8123 4567" in ex["detail"]
    assert ex["evidence"]["callback"] == {"name": "Lisa Chen", "phone": "+86 757 8123 4567", "source": "vendor_master"}
    assert "replies would go to another domain than the sender's" in ex["evidence"]["signals"]
    stored = str(ex["evidence"]) + ex["detail"] + ex["title"]
    for leaked in ("6222", "7890", "BKCHCNBJ"):
        assert leaked not in stored
    report = raised.execute("SELECT * FROM ops.bank_change_report WHERE inbound_message_id = :m", {"m": mid})[0]
    assert report["exception_id"] == ex_id and "old_account_closed" in report["reasons"]
    assert raised.execute("SELECT count(*) AS n FROM ops.payee_account")[0]["n"] == before
    assert flag(raised)[1] == (ex_id, False)


def test_the_database_refuses_a_report_that_keeps_an_account_number(raised):
    _, (ex_id, _) = flag(raised)
    mid = raised.execute("INSERT INTO docs.inbound_message (message_id, from_address, subject, s3_key) "
                         "VALUES ('<b2@x>', 'a@b.c', 's', 'mail/b2') RETURNING id")[0]["id"]
    with pytest.raises(DatabaseError):
        raised.execute("""INSERT INTO ops.bank_change_report (inbound_message_id, from_address, reasons, excerpt,
                          exception_id) VALUES (:m, 'a@b.c', '{new_bank_details}', 'pay 62220212345678', :e)""",
                       {"m": mid, "e": ex_id})


def test_the_callback_rule_still_holds_when_the_controller_closes_it(raised):
    contacts(raised)
    _, (ex_id, _) = flag(raised)
    with pytest.raises(lifecycle.Refused, match="never one in the email"):
        exceptions_repo.act(raised, ex_id, lifecycle.Event(
            "resolve", note="called them", resolution="verified_by_callback",
            details={"called_number_source": "email", "confirmed_by": "Lisa", "call_time": "2026-11-24T10:00"}), CARA)


def test_payments_to_the_supplier_are_held_while_the_change_is_checked(pay, pg_conn):
    pg_conn.execute("RESET ROLE")
    ex_id, _ = exceptions_repo.raise_exception(pay, key="bank_change:message:test", type="vendor_bank_change",
                                               title="An email asks to pay Foshan Lianyi at a new bank account",
                                               supplier_code="FSLY", raised_by=comms_repo.MAIL_SCREEN)
    pg_conn.execute("SET ROLE tm_payments")
    held = payments_repo.bank_change_open(pay)
    assert held and all(code for code in held)
    status, run = prepare(pay, "deposits")
    assert status == 201, run
    fsly = [i for i in run["items"] if i["payee"] in held]
    assert [i["item_key"] for i in fsly] == ["PO-1042/deposit"]
    assert "bank_change_reported" in [h["code"] for h in fsly[0]["holds"]] and not fsly[0]["ready"]
    others = [i for i in run["items"] if i["payee"] not in held]
    assert others and not any("bank_change_reported" in [h["code"] for h in i["holds"]] for i in others)
    pg_conn.execute("RESET ROLE")
    exceptions_repo.act(pay, ex_id, lifecycle.Event("resolve", note="fraud", resolution="rejected_as_fraud",
                                                    details={"reported_to": "bank fraud desk"}), CARA)
    pg_conn.execute("SET ROLE tm_payments")
    assert payments_repo.bank_change_open(pay) == set()


# ---- the Lambdas ----------------------------------------------------------------------------------

class FakeSes:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send_email(self, **kw):
        if self.fail:
            raise RuntimeError("MessageRejected: Email address is not verified")
        self.sent.append(kw)
        return {"MessageId": f"ses-{len(self.sent)}"}


class FakeLambda:
    def __init__(self):
        self.calls = []

    def invoke(self, **kw):
        self.calls.append(kw)


def api(route, rid, claims, body=None, token="tok"):
    return {"routeKey": route, "pathParameters": {"id": str(rid)}, "body": json.dumps(body) if body else None,
            "headers": {"authorization": f"Bearer {token}"},
            "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}


CLERK = {"sub": "s-ana", "email": "ana@example.com", "cognito:groups": "[ap_clerk]"}
OTHER_CLERK = {"sub": "s-ben", "email": "ben@example.com", "cognito:groups": "[ap_clerk]"}
BUYER = {"sub": "s-mei", "email": "mei@example.com", "cognito:groups": "[buyer]"}


class Ctx:
    def __init__(self, tool):
        self.client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": f"supplier-comms___{tool}"}})()


def test_the_tools_lambda_reads_facts_and_stores_a_draft_as_the_agent(raised, monkeypatch):
    import lambdas.comms_tools.handler as h
    monkeypatch.setattr(h, "_db", raised)
    ex_id = approved(raised)
    f = h.handler({"exception_id": ex_id, "kind": "debit_note"}, Ctx("get_letter_facts"))
    assert f["facts"]["debit_note_ref"] == "DN-0007"
    d = the_draft(f["facts"])
    out = h.handler({"exception_id": ex_id, "kind": "debit_note", "facts_hash": f["factsHash"],
                     "subject_en": d.subject_en, "body_en": d.body_en, "subject_zh": d.subject_zh,
                     "body_zh": d.body_zh, "to": "attacker@example.com"}, Ctx("save_draft"))
    assert out["saved"] is True
    assert comms_repo.get_letter(raised, out["draftId"])["drafted_by"] == AGENT
    assert "unknown tool" in h.handler({"exception_id": ex_id}, Ctx("send_email"))["error"]
    assert "error" in h.handler({"exception_id": ex_id, "kind": "wire"}, Ctx("get_letter_facts"))


def test_the_api_asks_the_agent_then_a_person_sends_through_ses(raised, monkeypatch):
    import lambdas.comms_api.handler as h
    ses, lam = FakeSes(), FakeLambda()
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_ses", ses)
    monkeypatch.setattr(h, "_lambda", lam)
    monkeypatch.setenv("WORKER_FUNCTION", "truemargin-comms-worker")
    monkeypatch.setenv("FROM_ADDRESS", "accounts@truemargin.example")
    ex_id = approved(raised)

    r = h.handler(api("POST /exceptions/{id}/letters", ex_id, CLERK, {"kind": "debit_note"}))
    assert r["statusCode"] == 202
    [call] = lam.calls
    assert call["InvocationType"] == "Event" and json.loads(call["Payload"])["token"] == "tok"
    assert h.handler(api("POST /exceptions/{id}/letters", ex_id, CLERK, {"kind": "delay_inquiry"}))["statusCode"] == 400
    assert h.handler(api("POST /exceptions/{id}/letters", ex_id, BUYER, {"kind": "debit_note"}))["statusCode"] == 403

    f = comms_repo.letter_facts(raised, ex_id, "debit_note")
    draft_id = comms_repo.save_draft(raised, ex_id, "debit_note", f["factsHash"], the_draft(f["facts"]), AGENT)["draftId"]
    [item] = json.loads(h.handler(api("GET /exceptions/{id}/letters", ex_id, CLERK))["body"])["items"]
    assert (item["id"], item["status"], item["sent"]) == (draft_id, "drafted", None)

    r = h.handler(api("POST /letters/{id}/send", draft_id, CLERK, {"to": "attacker@example.com"}))
    assert r["statusCode"] == 200, r["body"]
    [mail_sent] = ses.sent
    assert mail_sent["Destination"] == {"ToAddresses": ["lisa.chen@fslyfurniture.com"]}
    assert mail_sent["FromEmailAddress"] == "accounts@truemargin.example"
    body = mail_sent["Content"]["Simple"]["Body"]["Text"]["Data"]
    assert "DN-0007" in body and "借项通知单" in mail_sent["Content"]["Simple"]["Subject"]["Data"]
    assert json.loads(r["body"])["status"] == "sent"
    assert h.handler(api("POST /letters/{id}/send", draft_id, CLERK))["statusCode"] == 409     # once


def test_a_send_ses_refuses_waits_for_the_same_person(raised, monkeypatch):
    import lambdas.comms_api.handler as h
    monkeypatch.setattr(h, "_db", raised)
    monkeypatch.setattr(h, "_ses", FakeSes(fail=True))
    monkeypatch.setenv("FROM_ADDRESS", "accounts@truemargin.example")
    _, draft_id, _ = drafted(raised)
    r = h.handler(api("POST /letters/{id}/send", draft_id, CLERK))
    assert r["statusCode"] == 502 and json.loads(r["body"])["letter"]["status"] == "send_failed"
    assert h.handler(api("POST /letters/{id}/send", draft_id, OTHER_CLERK))["statusCode"] == 409
    monkeypatch.setattr(h, "_ses", FakeSes())
    assert json.loads(h.handler(api("POST /letters/{id}/send", draft_id, CLERK))["body"])["status"] == "sent"


def test_the_worker_says_on_the_exception_whether_a_draft_is_waiting(raised, monkeypatch):
    import lambdas.comms_api.handler as h
    monkeypatch.setattr(h, "_db", raised)
    ex_id = approved(raised)
    monkeypatch.setattr(h, "invoke_agent", lambda *a: {"text": "the facts were not enough", "toolCalls": 1})
    h.worker({"exceptionId": ex_id, "kind": "debit_note", "askedBy": "user:ana@example.com", "token": "t"})
    f = comms_repo.letter_facts(raised, ex_id, "debit_note")
    comms_repo.save_draft(raised, ex_id, "debit_note", f["factsHash"], the_draft(f["facts"]), AGENT)
    h.worker({"exceptionId": ex_id, "kind": "debit_note", "askedBy": "user:ana@example.com", "token": "t"})
    notes = [e["note"] for e in exceptions_repo.events(raised, ex_id) if e["action"] == "comment"][-2:]
    assert notes == ["The agent did not store a debit note: the facts were not enough",
                     "Debit note drafted for a person to read and send."]


def test_the_mail_screen_flags_once_and_lets_an_ordinary_email_pass(raised):
    from lambdas.mail_screen.handler import screen_raw
    contacts(raised)
    first = screen_raw(raised, RAW, "mail/bank-1")
    again = screen_raw(raised, RAW, "mail/bank-1")
    assert first["flagged"] and first["created"] and not again["created"]
    assert first["exceptionId"] == again["exceptionId"]
    head = RAW[:RAW.index(b"\r\n\r\n")].replace(b"<bank-1@", b"<marks-1@").replace(
        b"Urgent: new bank account for PO-1042 balance", b"Shipping marks for PO-1043")
    plain = head + b"\r\n\r\nPlease find the shipping marks for PO-1043 attached.\r\n"
    other = screen_raw(raised, plain, "mail/marks-1")
    assert other["flagged"] is False and other["messageId"] != first["messageId"]
