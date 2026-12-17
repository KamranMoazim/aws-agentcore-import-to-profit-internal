"""Landed cost API (day 10).

    GET  /shipments/{shipmentRef}/landed-cost   the latest version (?version=N for an older one), with
                                                every cost's share of every line
    POST /shipments/{shipmentRef}/landed-cost   recompute now; a new version only if anything changed
    GET  /skus/{sku}/landed-cost                the SKU's cost per unit, every version, every shipment

IAM auth. Read and recompute only: a landed cost is never typed in, it's computed from the costs.
"""
from __future__ import annotations

import json

from db import costing_repo, freight_repo
from db.purchasing_repo import NotFound

_db = None


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def handler(event, _context=None, *, db=None):
    if db is None:
        global _db
        if _db is None:
            from db.runtime import data_api_from_env
            _db = data_api_from_env()
        db = _db
    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    query = event.get("queryStringParameters") or {}
    try:
        if route == "GET /skus/{sku}/landed-cost":
            return _resp(200, costing_repo.sku_history(db, (params.get("sku") or "").upper()))
        ref = (params.get("shipmentRef") or "").upper()
        if route == "GET /shipments/{shipmentRef}/landed-cost":
            v = query.get("version")
            if v is not None and not str(v).isdigit():
                return _resp(400, {"errors": ["version must be a whole number"]})
            return _resp(200, costing_repo.shipment_view(db, ref, int(v) if v is not None else None))
        if route == "POST /shipments/{shipmentRef}/landed-cost":
            out = costing_repo.run(db, ref, reason="requested")
            return _resp(201 if out["changed"] else 200, out)
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except (costing_repo.NoRate, freight_repo.Invalid) as e:
        return _resp(409, {"errors": [str(e)]})
    return _resp(404, {"errors": [f"no route {route}"]})
