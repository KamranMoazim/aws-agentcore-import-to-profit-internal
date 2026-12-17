"""PO API: POST /purchase-orders and GET /purchase-orders/{poNumber}.

Thin: parse, validate with truemargin.purchasing, store with db.purchasing_repo.
The route is behind IAM auth on the HTTP API; nothing here trusts the caller's body
beyond the validation below.
"""
from __future__ import annotations

import json
import os

from db import purchasing_repo
from db.executor import DatabaseError, DataApiExecutor
from truemargin import purchasing

_db = None


def database():
    global _db
    if _db is None:
        import boto3
        _db = DataApiExecutor(boto3.client("rds-data"), os.environ["CLUSTER_ARN"],
                              os.environ["SECRET_ARN"], os.environ["DB_NAME"])
    return _db


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def handler(event, _context=None):
    route = event.get("routeKey", "")
    db = database()
    if route == "POST /purchase-orders":
        try:
            raw = json.loads(event.get("body") or "{}")
            po = purchasing.from_json(raw)
            warnings = purchasing.validate(po)
        except json.JSONDecodeError:
            return _resp(400, {"errors": ["body is not JSON"]})
        except purchasing.Problems as p:
            return _resp(400, {"errors": p.errors, "warnings": p.warnings})
        try:
            purchasing_repo.create(db, po)
        except purchasing_repo.Conflict as c:
            return _resp(409, {"errors": [str(c)]})
        except purchasing_repo.NotFound as n:
            return _resp(422, {"errors": [str(n)]})
        except DatabaseError as e:
            return _resp(422, {"errors": [f"the database refused the PO: {e}"]})
        return _resp(201, {**purchasing.to_json(po), "warnings": warnings})
    if route == "GET /purchase-orders/{poNumber}":
        number = (event.get("pathParameters") or {}).get("poNumber", "")
        try:
            po = purchasing_repo.get(db, number)
        except purchasing_repo.NotFound:
            return _resp(404, {"errors": [f"{number} not found"]})
        return _resp(200, purchasing.to_json(po))
    return _resp(404, {"errors": [f"no route {route}"]})
