"""Three-way match (day 12). One code bundle, two entry points.

    on_receipt   EventBridge rule: a "Receipt stored" event from the Cin7 poll -> match that PO
    api          GET  /matches/{poNumber}   the PO's lines as matched now (read only)
                 POST /matches/{poNumber}   match now, then return the lines

Both run the same `matching_repo.run`, which writes nothing when the inputs have not changed,
so a repeated event or a second press costs one read and changes nothing. The API is behind
IAM auth; the caller's IAM identity is recorded on the run it starts.

Day 13: after a match, both start the debit note workflow for each short outside tolerance
that has no note yet (one execution per variance, named after it, so a second start is
refused), and put the shipment's "Goods Received" event for the ledger once every PO in it
is counted and matched (once per shipment; source "truemargin", which day 17 posts).
"""
from __future__ import annotations

import json
import logging
import os
import re

from db import claims_repo, matching_repo
from db.purchasing_repo import NotFound
from db.runtime import data_api_from_env

log = logging.getLogger()
log.setLevel(logging.INFO)

LEDGER_SOURCE = "truemargin"
_db = None
_sfn = None
_events = None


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


def events():
    global _events
    if _events is None:
        import boto3
        _events = boto3.client("events")
    return _events


def execution_name(variance_key: str) -> str:
    """dn-PO-1042-2-quantity_short: one execution per variance (names allow letters, digits, - and _)."""
    return ("dn-" + re.sub(r"[^A-Za-z0-9_-]", "-", variance_key))[:80]


def follow_up(db, po_number: str) -> dict:
    """What a match leads to: debit notes to draft, and the shipment's Goods Received."""
    started = []
    for key in claims_repo.to_draft(db, po_number):
        try:
            sfn().start_execution(stateMachineArn=os.environ["DEBIT_NOTE_MACHINE_ARN"], name=execution_name(key),
                                  input=json.dumps({"varianceKey": key}))
            started.append(key)
        except sfn().exceptions.ExecutionAlreadyExists:
            pass                                    # drafting already started for this variance
    out = {"debitNotesStarted": started, "goodsReceived": None}
    ship = claims_repo.shipment_of(db, po_number)
    if ship:
        detail, why = claims_repo.goods_received(db, ship)
        if detail is None:
            out["goodsReceived"] = why
        else:
            seen = claims_repo.sent_before(db, claims_repo.GOODS_RECEIVED, detail)
            if seen == "new":
                resp = events().put_events(Entries=[{
                    "Source": LEDGER_SOURCE, "DetailType": claims_repo.GOODS_RECEIVED,
                    "EventBusName": os.environ.get("EVENT_BUS_NAME", "default"), "Detail": json.dumps(detail)}])
                if resp.get("FailedEntryCount"):
                    raise RuntimeError(f"EventBridge refused Goods Received for {ship}")
                claims_repo.mark_sent(db, claims_repo.GOODS_RECEIVED, detail)
            elif seen == "changed":
                log.warning(json.dumps({"goodsReceived": ship, "problem": "changed after it was sent; not resent"}))
            out["goodsReceived"] = seen
    return out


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
    after = follow_up(database(), po)
    log.info(json.dumps({**{k: out[k] for k in ("poNumber", "runId", "outcome", "linesChanged",
                                                "exceptionsRaised", "exceptionsCleared")}, **after}))
    return {"status": "ok", **{k: out[k] for k in ("poNumber", "runId", "outcome", "exceptionsRaised")}, **after}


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
            body["run"].update(follow_up(db, po))
            return _resp(200, body)
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    return _resp(404, {"errors": [f"no route {route}"]})
