"""Item API: check a supplier's lines against the item master, and let a person decide.

    POST /item-matches                 a quote or price list: every line exact, suggested or unknown
    GET  /item-matches                 the review queue: codes waiting for a person
    POST /sku-mappings                 a person confirms code -> SKU and the unit conversion
    POST /sku-mappings/rejections      a person says "not this SKU"; it is not suggested again
    POST /sku-mappings/retire          a person takes a mapping out of use

Behind IAM auth. Who confirmed is the signed caller's ARN from the request context, never a
field in the body, so the mapping records a person the request cannot pretend to be.
"""
from __future__ import annotations

import json

from db import items_repo
from db.executor import DatabaseError
from db.purchasing_repo import Conflict, NotFound
from db.runtime import data_api_from_env
from integrations import titan
from truemargin import sku_match, uom

_db = None
_embedder = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def embedder():
    global _embedder
    if _embedder is None:
        _embedder = titan.from_env()
    return _embedder


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def caller(event) -> str | None:
    iam = ((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {}
    return iam.get("userArn")


def _body(event) -> dict:
    data = json.loads(event.get("body") or "{}")
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    return data


def _field(d: dict, name: str) -> str:
    v = d.get(name)
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{name} is required")
    return v.strip()


def handler(event, _context=None):
    route = event.get("routeKey", "")
    try:
        if route == "GET /item-matches":
            return _resp(200, {"open": items_repo.review_queue(database())})
        body = _body(event)
        if route == "POST /item-matches":
            supplier, ref, lines = sku_match.lines_from_quote(body)
            summary = items_repo.match_lines(database(), embedder(), supplier, ref, lines, source="quote")
            return _resp(200, {"sourceRef": ref, "summary": summary, "lines": items_repo.matches(database(), ref)})
        who = caller(event)
        if route == "POST /sku-mappings":
            c = items_repo.Confirmation(
                supplier_code=_field(body, "supplier_code"), item_code=_field(body, "item_code"),
                sku=_field(body, "sku"), supplier_uom=_field(body, "supplier_uom"),
                base_per_uom=_whole(body.get("base_per_uom")), confirmed_by=who or "",
                override_reason=body.get("override_reason"))
            return _resp(201, items_repo.confirm(database(), c))
        if route == "POST /sku-mappings/rejections":
            items_repo.reject(database(), _field(body, "supplier_code"), _field(body, "item_code"),
                              _field(body, "sku"), who or "", str(body.get("reason") or ""))
            return _resp(201, {"rejected": True})
        if route == "POST /sku-mappings/retire":
            mid = items_repo.retire(database(), _field(body, "supplier_code"), _field(body, "item_code"), who or "")
            return _resp(200, {"retiredMappingId": mid})
    except items_repo.Refused as e:
        return _resp(403, {"errors": [str(e)]})
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except Conflict as e:
        return _resp(409, {"errors": [str(e)]})
    except (sku_match.Invalid, uom.UnitError, ValueError) as e:
        return _resp(400, {"errors": [str(e)]})
    except DatabaseError as e:
        return _resp(422, {"errors": [f"the database refused it: {e}"]})
    return _resp(404, {"errors": [f"no route {route}"]})


def _whole(v) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError("base_per_uom must be a whole number")
    return v
