"""Duty API: classification, the estimate, and what the broker entered.

    PUT  /skus/{sku}/hts                       {"htsno": "9403.60.8081", "basis": "..."}
    POST /shipments/{shipmentRef}/duty-estimates   {"entryDate": "2026-11-28"} (optional)
    GET  /shipments/{shipmentRef}/duty         latest estimate, entry summaries, comparisons

IAM auth. Who classified a SKU is the signed caller's ARN from the request context, never a
field in the body: classification is a legal responsibility of the importer of record.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

from db import duty_repo
from db.purchasing_repo import NotFound
from truemargin.duty.fees import UnknownFeeYear

_db = None


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def caller(event) -> str | None:
    iam = ((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {}
    return iam.get("userArn")


def handler(event, _context=None, *, db=None, today: date | None = None):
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
        if route == "PUT /skus/{sku}/hts":
            who = caller(event)
            if not who:
                return _resp(403, {"errors": ["no signed caller"]})
            sku = (params.get("sku") or "").upper()
            duty_repo.classify(db, sku, str(body.get("htsno") or ""), by=who, basis=str(body.get("basis") or ""))
            return _resp(200, {"sku": sku, "htsno": body.get("htsno"), "classifiedBy": who})
        ref = (params.get("shipmentRef") or "").upper()
        if route == "POST /shipments/{shipmentRef}/duty-estimates":
            entry = body.get("entryDate")
            try:
                entry_date = date.fromisoformat(entry) if entry else None
            except (TypeError, ValueError):
                return _resp(400, {"errors": ["entryDate must be YYYY-MM-DD"]})
            saved = duty_repo.estimate_shipment(db, ref, estimated_on=today or datetime.now(timezone.utc).date(),
                                                entry_date=entry_date)
            return _resp(201, {"shipmentRef": ref, "version": saved.version, **saved.estimate.as_dict()})
        if route == "GET /shipments/{shipmentRef}/duty":
            return _resp(200, duty_repo.duty_view(db, ref))
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except (duty_repo.Invalid, UnknownFeeYear) as e:
        return _resp(400, {"errors": [str(e)]})
    return _resp(404, {"errors": [f"no route {route}"]})
