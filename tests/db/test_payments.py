"""The whole path to money against a real Postgres, with a fake bank built from the recorded
Mercury responses. Runs as the tm_payments role, like the payment Lambdas do."""
import json
from datetime import date

import pytest

from db import payments_repo, purchasing_repo
from db.executor import DatabaseError
from lambdas.payment_api import handler as api
from lambdas.payment_mercury import handler as bankfn
from tests.support import payments_example as px
from tests.support.mercury_fake import FakeBank
from truemargin.payments import codec, runs

EX = px.example()
P = EX["people"]
DISCREPANCY = EX["discrepancies"]["PO-1042"][0]


class FakeSfn:
    class exceptions:
        class ExecutionAlreadyExists(Exception):
            pass

    def __init__(self):
        self.started: list[dict] = []

    def start_execution(self, **kw):
        if any(s["name"] == kw["name"] for s in self.started):
            raise self.exceptions.ExecutionAlreadyExists(kw["name"])
        self.started.append(kw)
        return {"executionArn": "arn:test:" + kw["name"]}


@pytest.fixture()
def pay(db, pg_conn, monkeypatch):
    """Running example: POs from day 1, day 3's open discrepancy on PO-1042, payees and bank
    details as the AP clerk entered them and the controller verified them."""
    monkeypatch.setenv("PAYMENTS_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:111122223333:stateMachine:truemargin-payments")
    for number in ("PO-1042", "PO-1043"):
        purchasing_repo.create(db, px.po(number))
    db.execute("INSERT INTO docs.cross_check (scope, scope_ref, code, severity, message) "
               "VALUES ('po', 'PO-1042', :c, 'error', :m)", {"c": DISCREPANCY[0], "m": DISCREPANCY[1]})
    pg_conn.execute("SET ROLE tm_payments")
    try:
        for p in EX["payees"]:
            payments_repo.upsert_payee(db, p["code"], p["name"], p["kind"], p["country"], p.get("supplier_code"))
        for a in EX["accounts"]:
            acct = codec.account_from_json({**a, "verified_by": None, "verified_at": None}, P)
            payments_repo.add_account(db, acct, a.get("callback_note", ""))
            if a.get("verified_by"):
                payments_repo.verify_account(db, a["payee"], a["version"], P[a["verified_by"]], "call-back done")
        yield db
    finally:
        pg_conn.execute("RESET ROLE")


def call(db, route, who="ap_clerk", body=None, sfn=None, **params):
    event = {"routeKey": route, "pathParameters": params, "body": json.dumps(body or {}),
             "requestContext": {"authorizer": {"iam": {"userArn": P.get(who, who)}}}}
    r = api.handler(event, db=db, sfn=sfn or FakeSfn())
    return r["statusCode"], json.loads(r["body"])


def prepare(db, which="balances", who="ap_clerk"):
    spec = EX["runs"][which]
    body = {"run_date": spec["run_date"], "run_ref": spec["run_ref"], "include": spec.get("include", []),
            "evidence": EX["evidence"] if which == "balances" else
            {k: {**v, "bl_copy_received": None} for k, v in EX["evidence"].items()},
            "bills": EX["bills"]}
    return call(db, "POST /payment-runs", who, body)


def statuses(db, ref):
    return {q["item_key"]: q["status"] for q in payments_repo.get_run(db, ref)["requests"]}


def pay_deposits(db, bank):
    """Run 1: deposits prepared, approved, wires keyed by the controller, run closed."""
    prepare(db, "deposits")
    call(db, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", runRef="PR-2026-09-04")
    bankfn.submit({"runRef": "PR-2026-09-04"}, db=db, bank_=bank.client())
    for q in payments_repo.get_run(db, "PR-2026-09-04")["requests"]:
        body = {"bank_reference": f"FT26{q['id']:06d}"}
        if q["currency"] == "CNY":
            body["usd_debited"] = "1865.26"         # what the bank debited for CNY 13,290.00 (day 17's example)
        call(db, "POST /payment-requests/{requestId}/wire-sent", "controller", body, requestId=str(q["id"]))
    return bankfn.check({"runRef": "PR-2026-09-04"}, db=db, bank_=bank.client())


# ---- who may write ------------------------------------------------------------------------------

def test_only_the_payments_role_writes_payment_tables(db, pg_conn):
    with pytest.raises(Exception, match="only the payments role"):
        db.execute("INSERT INTO ops.payee (code, name, kind, country) VALUES ('EVIL', 'x', 'other', 'US')")
    pg_conn.execute("DROP ROLE IF EXISTS tm_other_test")
    pg_conn.execute("CREATE ROLE tm_other_test NOLOGIN")
    pg_conn.execute("GRANT USAGE ON SCHEMA ops TO tm_other_test")
    pg_conn.execute("SET ROLE tm_other_test")
    try:
        with pytest.raises(Exception, match="permission denied"):
            db.execute("INSERT INTO ops.payee (code, name, kind, country) VALUES ('EVIL', 'x', 'other', 'US')")
    finally:
        pg_conn.execute("RESET ROLE")
        pg_conn.execute("DROP OWNED BY tm_other_test")
        pg_conn.execute("DROP ROLE tm_other_test")


def test_payments_role_reads_pos_but_cannot_change_them(pay):
    with pytest.raises(Exception, match="permission denied"):
        pay.execute("UPDATE purchasing.purchase_order SET notes = 'x'")
    assert len(pay.execute("SELECT 1 FROM purchasing.purchase_order")) == 2


# ---- preparing ----------------------------------------------------------------------------------

def test_deposit_run_prepares_two_wires_from_the_database(pay):
    code, run = prepare(pay, "deposits")
    assert code == 201
    assert [(i["item_key"], i["amount"], i["currency"], i["rail"]) for i in run["items"]] == [
        ("PO-1042/deposit", "4152.00", "USD", "wire_instruction"),
        ("PO-1043/deposit", "13290.00", "CNY", "wire_instruction")]
    assert statuses(pay, "PR-2026-09-04") == {"PO-1042/deposit": "prepared", "PO-1043/deposit": "prepared"}


def test_balance_run_catches_every_planted_problem(pay):
    bank = FakeBank()
    pay_deposits(pay, bank)
    code, run = prepare(pay)
    assert code == 201
    assert run["ready_totals"] == {"USD": "510.00"}
    assert statuses(pay, "PR-2026-11-02") == {
        "PO-1042/balance": "held", "BILL/KEYSTONE/KCB264471": "prepared",
        "BILL/BLUEWATER/BWFINV263390": "held", "PO-1043/balance": "held"}
    stored = payments_repo.get_run(pay, "PR-2026-11-02")
    holds = {q["item_key"]: [h["code"] for h in q["holds"]] for q in stored["requests"]}
    assert holds["PO-1042/balance"] == ["open_document_discrepancy"]          # day 3: 95 lamps packed, 100 billed
    assert holds["PO-1043/balance"] == ["awaiting_bl_copy"]                   # asked for before the B/L copy
    assert holds["BILL/BLUEWATER/BWFINV263390"] == ["bank_details_unverified", "no_bank_recipient"]
    reasons = [s["reason"].split(":")[0] for s in stored["skipped"]]
    assert reasons.count("duplicate_bill") == 1 and reasons.count("already_in_a_run") == 2


def test_same_payable_cannot_be_live_in_two_runs(pay):
    prepare(pay, "deposits")
    again = runs.build_run("PR-2026-09-05", date(2026, 9, 5), px.payables(),
                           payments_repo.current_accounts(pay))                  # ignores in_flight on purpose
    with pytest.raises(payments_repo.Conflict):
        payments_repo.save_run(pay, again, P["ap_clerk"])
    assert pay.execute("SELECT count(*) AS n FROM ops.payment_run")[0]["n"] == 1


# ---- approving -----------------------------------------------------------------------------------

def test_preparer_cannot_approve_in_the_api_or_the_database(pay):
    prepare(pay, "deposits")
    sfn = FakeSfn()
    code, body = call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk", sfn=sfn, runRef="PR-2026-09-04")
    assert code == 403 and "prepared" in body["errors"][0] and sfn.started == []
    with pytest.raises(DatabaseError, match="preparer_cannot_approve"):
        pay.execute("UPDATE ops.payment_run SET status = 'approved', approved_by = prepared_by, approved_at = now()")


def test_agents_are_refused_by_the_api(pay):
    code, body = call(pay, "POST /payment-runs", "triage_agent", {"run_date": "2026-09-04"})
    assert code == 403 and "agent" in body["errors"][0]


def test_approve_starts_one_submit_named_after_the_run(pay):
    prepare(pay, "deposits")
    sfn = FakeSfn()
    code, body = call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", sfn=sfn, runRef="PR-2026-09-04")
    assert code == 200 and body["submit"] == "PR-2026-09-04-submit"
    assert [s["name"] for s in sfn.started] == ["PR-2026-09-04-submit"]
    code, _ = call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", sfn=sfn, runRef="PR-2026-09-04")
    assert code == 409 and len(sfn.started) == 1


def test_held_item_cannot_be_approved_even_by_sql(pay):
    pay_deposits(pay, FakeBank())
    prepare(pay)
    with pytest.raises(DatabaseError, match="cannot go from held to approved"):
        pay.execute("UPDATE ops.payment_request SET status = 'approved' WHERE item_key = 'PO-1043/balance'")
    with pytest.raises(DatabaseError, match="held_is_not_paid"):        # nor written straight in as approved
        pay.execute("""INSERT INTO ops.payment_request (run_id, item_key, source_kind, source_ref, payee_id,
                           payee_account_id, rail, amount_minor, currency, idempotency_key, status, holds)
                       SELECT run_id, 'PO-1043/x', source_kind, 'PO-1043/x', payee_id, payee_account_id, rail,
                              amount_minor, currency, 'k-x', 'approved', holds
                       FROM ops.payment_request WHERE item_key = 'PO-1043/balance'""")


def test_amount_and_payee_never_change_after_preparing(pay):
    prepare(pay, "deposits")
    with pytest.raises(DatabaseError, match="never change"):
        pay.execute("UPDATE ops.payment_request SET amount_minor = amount_minor + 100")


def test_history_is_append_only(pay, pg_conn):
    prepare(pay, "deposits")
    with pytest.raises(Exception, match="permission denied"):          # the payments role has no DELETE
        pay.execute("DELETE FROM ops.payment_event")
    pg_conn.execute("RESET ROLE")                                        # not even the database owner
    try:
        with pytest.raises(DatabaseError, match="append-only"):
            pay.execute("DELETE FROM ops.payment_event")
    finally:
        pg_conn.execute("SET ROLE tm_payments")


# ---- the bank ------------------------------------------------------------------------------------

def approved_balance_run(pay, bank):
    pay_deposits(pay, bank)
    prepare(pay)
    call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", runRef="PR-2026-11-02")


def test_wires_become_instructions_and_never_reach_the_bank_api(pay):
    bank = FakeBank()
    prepare(pay, "deposits")
    call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", runRef="PR-2026-09-04")
    out = bankfn.submit({"runRef": "PR-2026-09-04"}, db=pay, bank_=bank.client())
    assert (out["instructions"], out["submitted"], bank.posts) == (2, 0, 0)
    events = [e for e in payments_repo.get_run(pay, "PR-2026-09-04")["events"] if e["event"] == "instruction_ready"]
    assert {(e["detail"]["amount"], e["detail"]["currency"], e["detail"]["swift"]) for e in events} == {
        ("4152.00", "USD", "PRDBCNSZXXX"), ("13290.00", "CNY", "SLKBCNDGXXX")}


def test_deposit_wires_keyed_by_the_controller_are_announced_once(pay):
    bank = FakeBank()
    out = pay_deposits(pay, bank)
    assert sorted((r["detail_type"], r["detail"]["po_number"], r["detail"]["amount"], r["detail"]["currency"],
                   r["detail"].get("usd_paid")) for r in out["released"]) == [
        ("Deposit Paid", "PO-1042", "4152.00", "USD", None), ("Deposit Paid", "PO-1043", "13290.00", "CNY", "1865.26")]
    assert {r["source"] for r in out["released"]} == {"truemargin"}
    assert out["open"] == 0 and out["closed"] is True
    assert bankfn.check({"runRef": "PR-2026-09-04"}, db=pay, bank_=bank.client())["released"] == []
    assert payments_repo.get_run(pay, "PR-2026-09-04")["status"] == "closed"


def test_same_run_submitted_twice_creates_one_bank_request(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    first = bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    second = bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert (first["submitted"], second["submitted"], bank.posts, len(bank.requests)) == (1, 0, 1, 1)
    q = next(q for q in payments_repo.get_run(pay, "PR-2026-11-02")["requests"] if q["status"] == "submitted")
    assert q["item_key"] == "BILL/KEYSTONE/KCB264471"
    assert q["mercury_request_id"] == bank.by_key(q["idempotency_key"])["requestId"]


def test_a_timeout_on_submit_is_looked_up_not_resent(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    bank.timeout_next_post = True
    bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert bank.posts == 1 and len(bank.requests) == 1
    ev = [e for e in payments_repo.get_run(pay, "PR-2026-11-02")["events"] if e["event"] == "submitted"]
    assert ev[0]["detail"]["how"] == "found_after_timeout"


def test_release_in_the_bank_is_recorded_and_announced_for_the_ledger(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    pending = bankfn.check({"runRef": "PR-2026-11-02", "attempts": 0}, db=pay, bank_=bank.client())
    assert (pending["open"], pending["released"], pending["attempts"]) == (1, [], 1)
    bank.set_status("approved")
    out = bankfn.check({"runRef": "PR-2026-11-02", "attempts": 1}, db=pay, bank_=bank.client())
    [ev] = out["released"]
    assert (ev["source"], ev["detail_type"]) == ("truemargin", "Supplier Bill Paid")
    assert ev["detail"] == {
        "event_id": "truemargin:PR-2026-11-02:BILL/KEYSTONE/KCB264471", "payment_ref": "BILL/KEYSTONE/KCB264471",
        "payee": "KEYSTONE", "supplier_code": "KCB", "bill_ref": "BILL/KEYSTONE/KCB264471", "amount": "510.00", "currency": "USD",
        "rail": "ach", "paid_on": ev["detail"]["paid_on"], "mercury_request_id": bank.by_key(
            "truemargin:PR-2026-11-02:BILL/KEYSTONE/KCB264471")["requestId"]}
    assert out["closed"] is True and payments_repo.get_run(pay, "PR-2026-11-02")["status"] == "closed"


def test_cancel_before_submit_sends_nothing(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    code, out = call(pay, "POST /payment-runs/{runRef}/cancel", "controller", {"reason": "duplicate run"},
                     runRef="PR-2026-11-02")
    assert code == 200 and out["status"] == "cancelled" and "BILL/KEYSTONE/KCB264471" in out["cancelled"]
    res = bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert (res["submitted"], bank.posts) == (0, 0)
    assert set(statuses(pay, "PR-2026-11-02").values()) == {"cancelled"}


def test_cancel_after_submit_is_a_rejection_in_the_bank(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    code, out = call(pay, "POST /payment-runs/{runRef}/cancel", "ap_clerk", {"reason": "Keystone said hold"},
                     runRef="PR-2026-11-02")
    assert out["status"] == "cancel_requested" and out["reject_in_bank"] == ["BILL/KEYSTONE/KCB264471"]
    assert "Mercury" in out["next"]
    assert bankfn.check({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())["open"] == 1
    assert statuses(pay, "PR-2026-11-02")["BILL/KEYSTONE/KCB264471"] == "cancel_requested"
    bank.set_status("rejected")
    out = bankfn.check({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert out["released"] == [] and out["closed"] is True
    assert statuses(pay, "PR-2026-11-02")["BILL/KEYSTONE/KCB264471"] == "rejected"


def test_released_after_cancel_was_asked_is_flagged_for_recovery(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    call(pay, "POST /payment-runs/{runRef}/cancel", "ap_clerk", {"reason": "late"}, runRef="PR-2026-11-02")
    bank.set_status("approved")
    out = bankfn.check({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert len(out["released"]) == 1
    q = next(q for q in payments_repo.get_run(pay, "PR-2026-11-02")["requests"] if q["status"] == "released")
    assert any("second transaction" in f for f in q["flags"])


def test_money_that_moved_is_too_late_to_cancel(pay):
    bank = FakeBank()
    prepare(pay, "deposits")
    call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", runRef="PR-2026-09-04")
    bankfn.submit({"runRef": "PR-2026-09-04"}, db=pay, bank_=bank.client())
    first = payments_repo.get_run(pay, "PR-2026-09-04")["requests"][0]
    call(pay, "POST /payment-requests/{requestId}/wire-sent", "controller", {"bank_reference": "FT26000001"},
         requestId=str(first["id"]))
    code, out = call(pay, "POST /payment-runs/{runRef}/cancel", "controller", {"reason": "supplier asked"},
                     runRef="PR-2026-09-04")
    assert out["too_late"] == ["PO-1042/deposit"] and out["cancelled"] == ["PO-1043/deposit"]
    assert out["status"] == "closed" and any("recall" in s for s in out["recovery"])


def test_recipient_edited_in_the_bank_after_callback_blocks_the_payment(pay):
    bank = FakeBank("recipient.keystone.edited.json")
    approved_balance_run(pay, bank)
    out = bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert (out["blocked"], bank.posts) == (1, 0)
    q = next(q for q in payments_repo.get_run(pay, "PR-2026-11-02")["requests"] if q["status"] == "blocked")
    assert q["flags"][0] == "account ends 9051 in the bank, 6614 in the verified file"


def test_bank_details_changed_after_approval_block_the_payment(pay):
    bank = FakeBank()
    approved_balance_run(pay, bank)
    new = codec.account_from_json({**EX["accounts"][4], "version": 2, "account_last4": "9051", "source": "email",
                                   "verified_by": None, "verified_at": None}, P)
    payments_repo.add_account(pay, new)
    out = bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    assert (out["blocked"], bank.posts) == (1, 0)


# ---- bank details ------------------------------------------------------------------------------

def test_bank_details_are_versions_not_edits(pay):
    with pytest.raises(DatabaseError, match="versioned"):
        pay.execute("UPDATE ops.payee_account SET account_last4 = '0000' WHERE version = 1")
    with pytest.raises(payments_repo.Conflict, match="next bank details version is 3"):
        payments_repo.add_account(pay, codec.account_from_json({**EX["accounts"][3], "version": 2}, P))


def test_whoever_entered_a_change_cannot_verify_it(pay):
    code, body = call(pay, "POST /payees/{payeeCode}/accounts/{version}/verify", "ap_clerk", {"note": "ok"},
                      payeeCode="BLUEWATER", version="2")
    assert code == 403
    with pytest.raises(DatabaseError):
        pay.execute("UPDATE ops.payee_account SET verified_by = entered_by, verified_at = now() WHERE version = 2")


def test_callback_exposes_the_fake_email_and_bluewater_is_paid_at_the_old_account(pay):
    bank = FakeBank()
    pay_deposits(pay, bank)
    code, _ = call(pay, "POST /payees/{payeeCode}/accounts/{version}/reject", "controller",
                   {"note": "Called Bluewater on the number in the agreement: no bank change. The email was fake."},
                   payeeCode="BLUEWATER", version="2")
    assert code == 200
    assert payments_repo.current_accounts(pay)["BLUEWATER"].account_last4 == "7720"
    code, run = prepare(pay)
    bw = next(i for i in run["items"] if i["payee"] == "BLUEWATER")
    assert bw["ready"] and bw["account_version"] == 1
    assert run["ready_totals"] == {"USD": "5370.00"}
    code, _ = call(pay, "POST /payees/{payeeCode}/accounts/{version}/verify", "controller", {"note": "x"},
                   payeeCode="BLUEWATER", version="2")
    assert code == 422                                              # already decided


def test_new_bank_details_from_the_api_start_unverified(pay):
    code, body = call(pay, "POST /payees/{payeeCode}/accounts", "ap_clerk",
                      {"version": 2, "rail": "ach", "currency": "USD", "account_last4": "5521", "source": "phone"},
                      payeeCode="KEYSTONE")
    assert code == 201 and body["verified"] is False
    assert not payments_repo.current_accounts(pay)["KEYSTONE"].verified


def test_a_yuan_wire_is_not_released_without_the_dollars_the_bank_debited(pay):
    bank = FakeBank()
    prepare(pay, "deposits")
    call(pay, "POST /payment-runs/{runRef}/approve", "ap_clerk_2", runRef="PR-2026-09-04")
    bankfn.submit({"runRef": "PR-2026-09-04"}, db=pay, bank_=bank.client())
    cny = next(q for q in payments_repo.get_run(pay, "PR-2026-09-04")["requests"] if q["currency"] == "CNY")
    code, out = call(pay, "POST /payment-requests/{requestId}/wire-sent", "controller",
                     {"bank_reference": "FT26000002"}, requestId=str(cny["id"]))
    assert code == 409 and "USD the bank debited" in out["errors"][0]
    with pytest.raises(Exception, match="check"):
        pay.execute("UPDATE ops.payment_request SET status = 'released', released_at = now() WHERE id = :i",
                    {"i": cny["id"]})


def test_released_deposits_post_to_day_17s_ledger_rules():
    """The payload is exactly what truemargin.posting turns into a balanced entry."""
    from truemargin import posting
    q = {"idempotency_key": "truemargin:PR-2026-09-04:PO-1043/deposit", "item_key": "PO-1043/deposit",
         "source_kind": "po_instalment", "source_ref": "PO-1043/deposit", "payee_code": "DGBW",
         "amount_minor": 1329000, "currency": "CNY", "rail": "wire_instruction",
         "released_at": "2026-09-08T15:00:00+00:00", "usd_debited_minor": 186526}
    ev = payments_repo.released_payment(q)
    entry = posting.entry_for(posting.Event.from_eventbridge(
        {"id": "x", "source": ev["source"], "detail-type": ev["detail_type"], "detail": ev["detail"]}),
        posting.LinesFacts())
    lines = {(ln.account, ln.side.value if hasattr(ln.side, "value") else ln.side) for ln in entry.lines}
    assert lines == {("1210", "debit"), ("1000", "credit")}
    assert entry.entry_date.isoformat() == "2026-09-08" and entry.key == "event:truemargin:PR-2026-09-04:PO-1043/deposit"
