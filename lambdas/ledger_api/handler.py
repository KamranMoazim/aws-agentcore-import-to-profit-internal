"""Ledger API: post a journal entry, read it, reverse it, and the trial balance.

    POST /journal-entries                   Idempotency-Key header (or "key" in the body)
    GET  /journal-entries/{entryId}
    POST /journal-entries/{entryId}/reversals   Idempotency-Key header optional
    GET  /trial-balance?as_of=2026-11-30

Behind IAM auth. Most entries come from events (day 17), not from people; this API is for
the controller's manual entries and for reading the books. There is no PUT and no DELETE.
"""
from __future__ import annotations

import json
from datetime import date

from db import ledger_repo
from db.runtime import data_api_from_env
from truemargin import ledger

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def _resp(status: int, body: dict, headers: dict | None = None) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json", **(headers or {})},
            "body": json.dumps(body)}


def _header(event: dict, name: str) -> str | None:
    for k, v in (event.get("headers") or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def _entry_id(event: dict) -> int | None:
    raw = (event.get("pathParameters") or {}).get("entryId", "")
    return int(raw) if raw.isdigit() else None


def handler(event, _context=None):
    route = event.get("routeKey", "")
    db = database()
    if route == "POST /journal-entries":
        try:
            body = json.loads(event.get("body") or "{}")
        except json.JSONDecodeError:
            return _resp(400, {"errors": ["body is not JSON"]})
        key = _header(event, "Idempotency-Key") or body.get("key")
        if not key:
            return _resp(400, {"errors": ["an Idempotency-Key header is required"]})
        body["key"] = key
        try:
            entry = ledger.from_json(body)
            posted = ledger_repo.post(db, entry)
        except (ledger.Invalid, ledger.Unbalanced) as e:
            return _resp(422, {"errors": [str(e)]})
        except ledger_repo.KeyReused as e:
            return _resp(409, {"errors": [str(e)]})
        except ledger_repo.Refused as e:
            return _resp(422, {"errors": [f"the database refused the entry: {e}"]})
        return _posted(db, posted)
    if route == "GET /journal-entries/{entryId}":
        eid = _entry_id(event)
        try:
            return _resp(200, ledger.to_json(ledger_repo.get(db, eid), eid)) if eid else _resp(404, {"errors": ["no such entry"]})
        except ledger_repo.NotFound as e:
            return _resp(404, {"errors": [str(e)]})
    if route == "POST /journal-entries/{entryId}/reversals":
        eid = _entry_id(event)
        try:
            body = json.loads(event.get("body") or "{}")
            on = date.fromisoformat(body["entry_date"]) if body.get("entry_date") else date.today()
        except (json.JSONDecodeError, ValueError) as e:
            return _resp(400, {"errors": [f"bad request: {e}"]})
        try:
            if eid is None:
                raise ledger_repo.NotFound("no such entry")
            posted = ledger_repo.reverse(db, eid, on, _header(event, "Idempotency-Key"), body.get("reason", ""))
        except ledger_repo.NotFound as e:
            return _resp(404, {"errors": [str(e)]})
        except (ledger_repo.AlreadyReversed, ledger_repo.KeyReused) as e:
            return _resp(409, {"errors": [str(e)]})
        except ledger_repo.Refused as e:
            return _resp(422, {"errors": [str(e)]})
        return _posted(db, posted)
    if route == "GET /trial-balance":
        q = event.get("queryStringParameters") or {}
        try:
            as_of = date.fromisoformat(q["as_of"]) if q.get("as_of") else None
        except ValueError:
            return _resp(400, {"errors": ["as_of must be YYYY-MM-DD"]})
        return _resp(200, {"as_of": as_of.isoformat() if as_of else None,
                           **ledger_repo.tb_json(ledger_repo.trial_balance(db, as_of))})
    return _resp(404, {"errors": [f"no route {route}"]})


def _posted(db, posted: ledger_repo.Posted) -> dict:
    body = ledger.to_json(ledger_repo.get(db, posted.entry_id), posted.entry_id)
    if posted.replayed:
        return _resp(200, body, {"Idempotent-Replayed": "true"})
    return _resp(201, body)
