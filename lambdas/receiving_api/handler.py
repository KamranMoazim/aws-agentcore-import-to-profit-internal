"""Receiving API: what arrived for a shipment, against what was announced.

    GET /receiving/{shipmentRef}     per PO and SKU: stated, packed, received, damaged, accepted;
                                     the findings; every receipt version and how often it was seen

Behind IAM auth on the HTTP API. Read only: it recomputes the check from stored receipts.
"""
from __future__ import annotations

import json

from db import purchasing_repo, receiving_repo, shipments_repo
from db.runtime import data_api_from_env

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def handler(event, _context=None):
    route = event.get("routeKey", "")
    if route != "GET /receiving/{shipmentRef}":
        return _resp(404, {"errors": [f"no route {route}"]})
    ref = ((event.get("pathParameters") or {}).get("shipmentRef") or "").upper()
    db = database()
    try:
        rep = receiving_repo.report(db, ref)
    except purchasing_repo.NotFound:
        return _resp(404, {"errors": [f"{ref} not found"]})
    body = rep.as_json()
    body["receipts"] = receiving_repo.receipt_history(db, list(shipments_repo.booking(db, ref).po_numbers))
    return _resp(200, body)
