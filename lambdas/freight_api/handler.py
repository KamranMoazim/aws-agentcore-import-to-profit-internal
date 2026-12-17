"""Freight API: the forwarder's quotes, a shipment's freight estimate, and what it has cost so far.

    PUT  /freight-quotes/{quoteRef}                the rate confirmation, as the forwarder sent it
    POST /shipments/{shipmentRef}/freight-estimate {"quoteRef": "..."} (optional: else the valid one)
    GET  /shipments/{shipmentRef}/costs            estimate, accruals, bills and the current cost lines

IAM auth. Who stored a quote is the signed caller's ARN, never a field in the body.
"""
from __future__ import annotations

import json

from db import freight_repo
from db.purchasing_repo import NotFound

_db = None


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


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
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _resp(400, {"errors": ["body is not JSON"]})
    if not isinstance(body, dict):
        return _resp(400, {"errors": ["body must be an object"]})
    try:
        if route == "PUT /freight-quotes/{quoteRef}":
            who = caller(event)
            if not who:
                return _resp(403, {"errors": ["no signed caller"]})
            ref = (params.get("quoteRef") or "").upper()
            q = freight_repo.quote_from_body(ref, body)
            new = freight_repo.store_quote(db, q, by=who)
            return _resp(201 if new else 200, {"quoteRef": ref, "stored": new, "storedBy": who})
        ref = (params.get("shipmentRef") or "").upper()
        if route == "POST /shipments/{shipmentRef}/freight-estimate":
            quote_ref = body.get("quoteRef")
            return _resp(201, freight_repo.estimate_freight(db, ref, quote_ref=str(quote_ref).upper()
                                                            if quote_ref else None))
        if route == "GET /shipments/{shipmentRef}/costs":
            return _resp(200, freight_repo.costs_view(db, ref))
    except (NotFound, freight_repo.NoQuote) as e:
        return _resp(404, {"errors": [str(e)]})
    except freight_repo.Invalid as e:
        return _resp(400, {"errors": [str(e)]})
    return _resp(404, {"errors": [f"no route {route}"]})
