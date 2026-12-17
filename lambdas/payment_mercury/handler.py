"""The only code that talks to the bank. Three Step Functions tasks:

submit  ask Mercury to queue each approved ACH payment (a person releases it in Mercury), and
        prepare each factory wire as an instruction for a person to key in
check   read each queued request back, record what the bank says, and hand newly released
        payments to the workflow, which announces them for the ledger
stale   nothing moved for days: leave a record for the controller

It runs as the tm_payments database role and is the only function that can read the Mercury
token. The token's only scope is RequestSendMoney: it can ask the bank, never release.
"""
from __future__ import annotations

import json
import os

from db import payments_repo
from db.executor import DataApiExecutor
from integrations.mercury import MercuryClient, MercuryError
from truemargin.money import Money
from truemargin.payments import controls, instructions
from truemargin.payments.model import PaymentItem, Rail, SourceKind

_db = None
_bank = None


def database():
    global _db
    if _db is None:
        import boto3
        _db = DataApiExecutor(boto3.client("rds-data"), os.environ["CLUSTER_ARN"],
                              os.environ["SECRET_ARN"], os.environ["DB_NAME"])
    return _db


def bank() -> tuple[MercuryClient, str]:
    """The token and the account id live in one secret only this function can read."""
    global _bank
    if _bank is None:
        import boto3
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["MERCURY_SECRET_ARN"])
        secret = json.loads(raw["SecretString"])
        _bank = (MercuryClient(secret["token"], base_url=os.environ["MERCURY_BASE_URL"]), secret["accountId"])
    return _bank


def _item(q: dict) -> PaymentItem:
    return PaymentItem(item_key=q["item_key"], source_kind=SourceKind(q["source_kind"]), payee_code=q["payee_code"],
                       amount=Money(q["amount_minor"], q["currency"]), due_date=None, memo=q["memo"],
                       rail=Rail(q["rail"]), account_version=q["account_version"],
                       idempotency_key=q["idempotency_key"])


def submit(event, _context=None, *, db=None, bank_=None):
    db = db or database()
    client, account_id = bank_ or bank()
    run_ref = event["runRef"]
    out = {"runRef": run_ref, "submitted": 0, "instructions": 0, "blocked": 0, "attempts": 0}
    accounts = payments_repo.current_accounts(db)
    names = payments_repo.payee_names(db)
    with db.transaction() as tx:
        run, todo = payments_repo.claim_for_submit(tx, run_ref)      # locks the run: one submit at a time
        for q in todo:
            acct = accounts.get(q["payee_code"])
            if acct is None or acct.version != q["account_version"] or not acct.verified:
                payments_repo.mark_blocked(tx, q, ["bank details changed or lost their verification after approval"])
                out["blocked"] += 1
                continue
            if q["rail"] == Rail.WIRE_INSTRUCTION.value:
                payments_repo.mark_instruction_ready(tx, q, instructions.wire_instruction(
                    _item(q), acct, names[q["payee_code"]]))
                out["instructions"] += 1
                continue
            try:
                recipient = client.get_recipient(acct.mercury_recipient_id)
            except MercuryError as e:
                payments_repo.mark_blocked(tx, q, [f"could not read the bank recipient: {e}"])
                out["blocked"] += 1
                continue
            problems = controls.recipient_matches(acct.account_last4, acct.routing_last4, recipient)
            if problems:
                payments_repo.mark_blocked(tx, q, problems)
                out["blocked"] += 1
                continue
            amount = Money(q["amount_minor"], q["currency"])
            resp, how = client.submit_once(
                account_id, recipient_id=acct.mercury_recipient_id, amount=controls.to_mercury_amount(amount),
                idempotency_key=q["idempotency_key"], payment_method="ach", note=q["memo"],
                external_memo=f"Oakline Home Co. {q['memo']}")
            mismatch = controls.reconcile(amount, acct.mercury_recipient_id, "ach", resp)
            payments_repo.mark_submitted(tx, q, resp, how, mismatch)
            out["submitted"] += 1
        if todo:
            payments_repo.mark_run_submitted(tx, run["id"])
    out["open"] = _open_count(db, run_ref)
    out["runStatus"] = payments_repo.get_run(db, run_ref)["status"]
    return out


def _open_count(db, run_ref: str) -> int:
    run = payments_repo.get_run(db, run_ref)
    return sum(1 for q in run["requests"] if q["status"] in controls.OPEN_REQUEST)


def check(event, _context=None, *, db=None, bank_=None):
    db = db or database()
    run_ref = event["runRef"]
    run = payments_repo.get_run(db, run_ref)
    client = None
    with db.transaction() as tx:
        for q in payments_repo.requests(tx, run["id"], ("submitted", "cancel_requested"), lock=True):
            if q["rail"] != Rail.ACH.value:
                continue
            client = client or (bank_ or bank())[0]
            resp = client.get_send_money_request(q["mercury_request_id"])
            problems = controls.reconcile(Money(q["amount_minor"], q["currency"]), q["mercury_recipient_id"],
                                          "ach", resp)
            payments_repo.record_bank_status(tx, q, resp, problems)
        announced = {e["request_id"] for e in run["events"] if e["event"] == "announced"}
        released = []
        for q in payments_repo.requests(tx, run["id"], ("released",)):
            if q["id"] in announced:
                continue
            payload = payments_repo.released_payment(q)
            payments_repo._event(tx, run["id"], "announced", "payment-lambda", q["id"], payload)
            released.append(payload)
        closed = payments_repo.close_if_done(tx, run["id"])
    return {"runRef": run_ref, "open": _open_count(db, run_ref), "released": released, "closed": closed,
            "attempts": int(event.get("attempts", 0)) + 1}


def stale(event, _context=None, *, db=None):
    db = db or database()
    run = payments_repo.get_run(db, event["runRef"])
    waiting = [q["item_key"] for q in run["requests"] if q["status"] in controls.OPEN_REQUEST]
    payments_repo._event(db, run["id"], "stale", "payment-lambda",
                         detail={"waiting": waiting, "note": "nothing released for days; the controller looks"})
    return {"runRef": event["runRef"], "waiting": waiting}


ACTIONS = {"submit": submit, "check": check, "stale": stale}


def handler(event, context=None):
    """One function, one role, one reader of the Mercury token; Step Functions says which step."""
    action = event.get("action")
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    return ACTIONS[action](event, context)
