"""The minimal approval endpoint (day 13). The full exception inbox comes on day 21.

    GET  /debit-notes/{noteNumber}            the note, its status, a 15-minute link to the PDF
    POST /debit-notes/{noteNumber}/decision   {"decision": "approve_credit" | "approve_refund" | "reject",
                                               "reason": "..."}   (a reason is required to reject)
    GET  /suppliers/{supplierCode}/credit     the supplier's credit balance per currency

IAM auth on every route. The decider is the caller's IAM ARN from the request context,
never a field in the body. It must be a person (an IAM user or a role session), not the
identity that drafted the note and not one of the system's own Lambda roles, and a note is
decided once. Approving sends the workflow's task token back with SendTaskSuccess; rejecting
with SendTaskFailure. This function can resume the debit note workflow and nothing else.
"""
from __future__ import annotations

import json
import logging
import os

from db import claims_repo
from db.executor import DatabaseError
from db.purchasing_repo import NotFound
from db.runtime import data_api_from_env
from truemargin.matching import debit_note as dn

log = logging.getLogger()
log.setLevel(logging.INFO)

REJECTED_ERROR = "DebitNoteRejected"
_db = None
_sfn = None
_s3 = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def sfn():
    global _sfn
    if _sfn is None:
        import boto3
        _sfn = boto3.client("stepfunctions")
    return _sfn


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def _caller(event) -> str:
    iam = (((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {})
    return iam.get("userArn") or ""


def system_roles() -> frozenset[str]:
    return frozenset(r for r in os.environ.get("SYSTEM_ROLES", "").split(",") if r)


def resume(token: str, decision: dn.Decision, output: dict) -> None:
    if decision is dn.Decision.REJECT:
        sfn().send_task_failure(taskToken=token, error=REJECTED_ERROR,
                                cause=f"{output['noteNumber']} rejected by {output['decidedBy']}")
    else:
        sfn().send_task_success(taskToken=token, output=json.dumps(output))


def _link(key: str | None) -> str | None:
    if not key:
        return None
    return s3().generate_presigned_url("get_object", Params={"Bucket": os.environ["NOTES_BUCKET"], "Key": key},
                                       ExpiresIn=900)


def handler(event, _context=None):
    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    db = database()
    try:
        if route == "GET /debit-notes/{noteNumber}":
            body = claims_repo.note(db, params.get("noteNumber", ""))
            body["draftPdfUrl"] = _link(body["draftPdfKey"])
            body["issuedPdfUrl"] = _link(body["issuedPdfKey"])
            return _resp(200, body)
        if route == "POST /debit-notes/{noteNumber}/decision":
            try:
                req = json.loads(event.get("body") or "{}")
            except json.JSONDecodeError:
                return _resp(400, {"errors": ["the body is not JSON"]})
            out = claims_repo.decide(db, params.get("noteNumber", ""), str(req.get("decision", "")),
                                     req.get("reason"), _caller(event), system_roles=system_roles(), resume=resume)
            log.info(json.dumps({"decided": out["noteNumber"], "decision": out["decision"], "by": out["decidedBy"]}))
            return _resp(200, out)
        if route == "GET /suppliers/{supplierCode}/credit":
            return _resp(200, claims_repo.supplier_credit(db, params.get("supplierCode", "")))
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except dn.Invalid as e:
        return _resp(400, {"errors": [str(e)]})
    except dn.NotAllowed as e:
        return _resp(403, {"errors": [str(e)]})
    except claims_repo.Stale as e:
        return _resp(409, {"errors": [str(e)]})
    except DatabaseError as e:
        return _resp(409, {"errors": [str(e).splitlines()[0]]})
    except sfn().exceptions.TaskTimedOut:
        return _resp(409, {"errors": ["the workflow stopped waiting (escalated); read the note and try again"]})
    except sfn().exceptions.InvalidToken:
        return _resp(409, {"errors": ["the workflow's token is not valid any more; nothing was recorded"]})
    return _resp(404, {"errors": [f"no route {route}"]})
