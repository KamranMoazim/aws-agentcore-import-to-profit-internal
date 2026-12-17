"""Payment API: the people's side of the path to money. IAM-signed requests only.

POST /payment-runs                                   an AP clerk prepares a run
GET  /payment-runs/{runRef}                           read a run, its items, holds and history
POST /payment-runs/{runRef}/approve                   a different person approves; the submit workflow starts
POST /payment-runs/{runRef}/cancel                    cancel what can be cancelled; say what cannot
POST /payment-requests/{requestId}/wire-sent          a person keyed the factory wire at the bank
POST /payees/{payeeCode}/accounts                     new bank details (a new version, unverified)
POST /payees/{payeeCode}/accounts/{version}/verify    the controller confirms by call-back
POST /payees/{payeeCode}/accounts/{version}/reject    the call-back says the change is not real

The caller is the IAM principal API Gateway verified. This function cannot reach the bank:
it has no Mercury secret. Approving starts the submit workflow with an execution name made
from the run, so a second approve (or a retry) cannot start a second submission.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone

from db import payments_repo
from db.executor import DatabaseError, DataApiExecutor
from truemargin.payments import codec, controls, runs
from truemargin.payments.model import PayeeAccount, Rail

_db = None
_sfn = None


def database():
    global _db
    if _db is None:
        import boto3
        _db = DataApiExecutor(boto3.client("rds-data"), os.environ["CLUSTER_ARN"],
                              os.environ["SECRET_ARN"], os.environ["DB_NAME"])
    return _db


def stepfunctions():
    global _sfn
    if _sfn is None:
        import boto3
        _sfn = boto3.client("stepfunctions")
    return _sfn


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def caller(event) -> str | None:
    iam = ((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {}
    return iam.get("userArn")


def execution_name(run_ref: str) -> str:
    return f"{run_ref}-submit"


def _prepare(db, body: dict, who: str) -> dict:
    run_date = date.fromisoformat(body["run_date"])
    run_ref = body.get("run_ref") or f"PR-{run_date.isoformat()}"
    evidence = body.get("evidence") or {}
    payables = payments_repo.po_payables(db, evidence) + [codec.bill_from_json(b) for b in body.get("bills", [])]
    run = runs.build_run(run_ref, run_date, payables, payments_repo.current_accounts(db),
                         discrepancies=payments_repo.open_discrepancies(db, sorted(evidence)),
                         in_flight=payments_repo.in_flight(db), include=set(body.get("include", [])),
                         bank_change_open=payments_repo.bank_change_open(db))
    payments_repo.save_run(db, run, who)
    return codec.run_to_json(run)


def handler(event, _context=None, *, db=None, sfn=None):
    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    db = db or database()
    try:
        who = controls.require_person(caller(event))
        body = json.loads(event.get("body") or "{}")
        if route == "POST /payment-runs":
            return _resp(201, _prepare(db, body, who))
        if route == "GET /payment-runs/{runRef}":
            return _resp(200, payments_repo.get_run(db, params["runRef"]))
        if route == "POST /payment-runs/{runRef}/approve":
            run = payments_repo.approve_run(db, params["runRef"], who)
            sfn = sfn or stepfunctions()
            try:
                sfn.start_execution(stateMachineArn=os.environ["PAYMENTS_STATE_MACHINE_ARN"],
                                    name=execution_name(run["run_ref"]), input=json.dumps({"runRef": run["run_ref"]}))
            except sfn.exceptions.ExecutionAlreadyExists:
                pass                                   # same name, same input: it is already running
            return _resp(200, {"run_ref": run["run_ref"], "status": run["status"],
                               "submit": execution_name(run["run_ref"])})
        if route == "POST /payment-runs/{runRef}/cancel":
            out = payments_repo.cancel_run(db, params["runRef"], who, body.get("reason") or "")
            if out["reject_in_bank"]:
                out["next"] = "the controller rejects these requests in Mercury; TrueMargin records the outcome"
            if out["too_late"]:
                out["recovery"] = list(controls.RECOVERY_STEPS)
            return _resp(200, out)
        if route == "POST /payment-requests/{requestId}/wire-sent":
            return _resp(200, payments_repo.mark_wire_sent(db, int(params["requestId"]), who,
                                                           body.get("bank_reference") or "",
                                                           body.get("usd_debited")))
        if route == "POST /payees/{payeeCode}/accounts":
            acct = PayeeAccount(
                payee_code=params["payeeCode"], version=int(body["version"]), rail=Rail(body["rail"]),
                currency=body["currency"], account_last4=body["account_last4"], entered_by=who,
                entered_at=datetime.now(timezone.utc), source=body["source"], bank_name=body.get("bank_name", ""),
                swift=body.get("swift"), routing_last4=body.get("routing_last4"),
                mercury_recipient_id=body.get("mercury_recipient_id"))
            payments_repo.add_account(db, acct, body.get("note", ""))
            return _resp(201, {"payee": acct.payee_code, "version": acct.version, "verified": False})
        if route in ("POST /payees/{payeeCode}/accounts/{version}/verify",
                     "POST /payees/{payeeCode}/accounts/{version}/reject"):
            fn = payments_repo.verify_account if route.endswith("verify") else payments_repo.reject_account
            fn(db, params["payeeCode"], int(params["version"]), who, body.get("note") or "")
            return _resp(200, {"payee": params["payeeCode"], "version": int(params["version"]),
                               "decision": route.rsplit("/", 1)[1]})
        return _resp(404, {"errors": [f"no route {route}"]})
    except controls.NotAllowed as e:
        return _resp(403, {"errors": [str(e)]})
    except payments_repo.NotFound as e:
        return _resp(404, {"errors": [f"not found: {e}"]})
    except payments_repo.Conflict as e:
        return _resp(409, {"errors": [str(e)]})
    except (ValueError, KeyError, json.JSONDecodeError) as e:
        return _resp(400, {"errors": [f"bad request: {e}"]})
    except DatabaseError as e:
        return _resp(422, {"errors": [f"the database refused it: {e}"]})
