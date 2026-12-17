"""Shipment API: record the forwarder's booking, and see the load check for it.

    POST /shipments                       the booking: container type, POs, booked estimates
    GET  /shipments/{shipmentRef}         booking, packed totals, fill, and every check

Behind IAM auth on the HTTP API, like the PO API. The GET computes the load check from what is
stored and does not write.
"""
from __future__ import annotations

import json

from db import packing_repo, purchasing_repo, shipments_repo
from db.executor import DatabaseError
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
    db = database()
    if route == "POST /shipments":
        try:
            s = shipments_repo.from_json(json.loads(event.get("body") or "{}"))
        except json.JSONDecodeError:
            return _resp(400, {"errors": ["body is not JSON"]})
        except shipments_repo.Invalid as e:
            return _resp(400, {"errors": [str(e)]})
        try:
            shipments_repo.create(db, s)
        except purchasing_repo.Conflict as c:
            return _resp(409, {"errors": [str(c)]})
        except purchasing_repo.NotFound as n:
            return _resp(422, {"errors": [str(n)]})
        except DatabaseError as e:
            return _resp(422, {"errors": [f"the database refused the shipment: {e}"]})
        return _resp(201, {"shipmentRef": s.shipment_ref, "poNumbers": list(s.po_numbers)})
    if route == "GET /shipments/{shipmentRef}":
        ref = ((event.get("pathParameters") or {}).get("shipmentRef") or "").upper()
        try:
            report = shipments_repo.load_report(db, ref)
        except purchasing_repo.NotFound:
            return _resp(404, {"errors": [f"{ref} not found"]})
        b = shipments_repo.booking(db, ref)
        body = report.as_json()
        body["poNumbers"] = list(b.po_numbers)
        body["documents"] = {po: [{"code": c["code"], "severity": c["severity"], "message": c["message"]}
                                  for c in packing_repo.cross_checks(db, "po", po)] for po in b.po_numbers}
        return _resp(200, body)
    return _resp(404, {"errors": [f"no route {route}"]})
