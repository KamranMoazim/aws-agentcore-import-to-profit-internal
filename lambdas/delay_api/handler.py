"""Delay API: what the rules found, who it hurts, and the review of the agent's draft.

    GET  /shipments/{shipmentRef}/delays     delays, their facts and drafts
    POST /delay-impacts/{impactId}/review    {"decision": "approved" | "rejected", "note": "..."}

IAM auth. The reviewer is the signed caller's ARN from the request context, never a field in
the body. Approving a draft records that a person read it; sending it is still theirs to do.
"""
from __future__ import annotations

import json

from db import delay_repo
from db.purchasing_repo import NotFound
from db.tracking_repo import shipment

_db = None


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body, default=str)}


def caller(event) -> str | None:
    iam = ((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {}
    return iam.get("userArn")


def handler(event, _context=None, *, db=None):
    if db is None:
        global _db
        if _db is None:
            from db.runtime import data_api_from_env
            _db = data_api_from_env()
        db = _db
    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    try:
        if route == "GET /shipments/{shipmentRef}/delays":
            ref = (params.get("shipmentRef") or "").upper()
            shipment(db, ref)
            last = delay_repo.last_delay(db, ref)
            return _resp(200, {"shipmentRef": ref, "now": delay_repo.assess(db, ref).as_dict(),
                               "lastDelayKey": last["delay_key"] if last else None,
                               "impacts": delay_repo.impacts(db, ref)})
        if route == "POST /delay-impacts/{impactId}/review":
            who = caller(event)
            if not who:
                return _resp(403, {"errors": ["no signed caller"]})
            try:
                impact_id = int(params.get("impactId") or "")
                body = json.loads(event.get("body") or "{}")
            except (ValueError, json.JSONDecodeError):
                return _resp(400, {"errors": ["impactId is a number and the body is JSON"]})
            if not isinstance(body, dict):
                return _resp(400, {"errors": ["body must be a JSON object"]})
            return _resp(200, delay_repo.review(db, impact_id, decision=body.get("decision", ""),
                                                reviewer_arn=who, note=str(body.get("note") or "")[:1000]))
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except delay_repo.Invalid as e:
        return _resp(409 if "already" in str(e) or "can't be approved" in str(e) else 400, {"errors": [str(e)]})
    return _resp(404, {"errors": [f"no route {route}"]})
