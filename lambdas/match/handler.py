"""Three-way match (day 12). One code bundle, two entry points.

    on_receipt   EventBridge rule: a "Receipt stored" event from the Cin7 poll -> match that PO
    api          GET  /matches/{poNumber}   the PO's lines as matched now (read only)
                 POST /matches/{poNumber}   match now, then return the lines

Both run the same `matching_repo.run`, which writes nothing when the inputs have not changed,
so a repeated event or a second press costs one read and changes nothing. The API is behind
IAM auth; the caller's IAM identity is recorded on the run it starts.
"""
from __future__ import annotations

import json
import logging

from db import matching_repo
from db.purchasing_repo import NotFound
from db.runtime import data_api_from_env

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def on_receipt(event, _context=None):
    detail = event.get("detail") or {}
    po = str(detail.get("poNumber") or "").strip().upper()
    if not po:
        log.warning(json.dumps({"match": "skipped", "reason": "no poNumber", "eventId": event.get("id")}))
        return {"status": "skipped"}
    try:
        out = matching_repo.run(database(), po, trigger="receipt", triggered_by=f"event:{event.get('id', '')}")
    except NotFound:
        log.warning(json.dumps({"match": "skipped", "reason": "unknown PO", "poNumber": po}))
        return {"status": "skipped"}
    log.info(json.dumps({k: out[k] for k in ("poNumber", "runId", "outcome", "linesChanged",
                                             "exceptionsRaised", "exceptionsCleared")}))
    return {"status": "ok", **{k: out[k] for k in ("poNumber", "runId", "outcome", "exceptionsRaised")}}


def _caller(event) -> str:
    iam = (((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {})
    return iam.get("userArn") or "unknown"


def api(event, _context=None):
    route = event.get("routeKey", "")
    po = ((event.get("pathParameters") or {}).get("poNumber") or "").strip().upper()
    db = database()
    try:
        if route == "GET /matches/{poNumber}":
            return _resp(200, matching_repo.current(db, po))
        if route == "POST /matches/{poNumber}":
            out = matching_repo.run(db, po, trigger="api", triggered_by=_caller(event))
            body = matching_repo.current(db, po)
            body["run"] = {k: out[k] for k in ("runId", "outcome", "linesChanged", "exceptionsRaised",
                                               "exceptionsCleared")}
            return _resp(200, body)
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    return _resp(404, {"errors": [f"no route {route}"]})
