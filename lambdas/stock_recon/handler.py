"""Nightly stock reconciliation and the inventory read routes (day 15). One bundle, two entry points.

    nightly   EventBridge Scheduler, 23:30 New York every night:
                read Cin7 stock on hand for Oakline's locations at Harborview, store it once,
                look at tonight's count against the book (differences stay pending), and look again
                at the previous count now that the book has caught up (what is still different
                goes to ops as a stock_difference exception).
    api       GET /inventory/reconciliation/{date}     both looks, locations, cycle counts, shrink
              GET /inventory/{sku}/reorder?asOf=        reorder point from measured lead times

Credentials come from the same Secrets Manager secret as day 11's poll (truemargin/cin7-core),
read on every run and never logged. Until the secret holds real values the run does nothing.
A Cin7 or database failure is raised: the schedule retries twice, then the event goes to the
dead-letter queue.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timezone

from db import stock_repo
from db.purchasing_repo import NotFound
from db.runtime import data_api_from_env
from integrations.cin7 import stock as cin7_stock
from integrations.cin7.client import Cin7Client, Credentials

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None
_secrets = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def secrets():
    global _secrets
    if _secrets is None:
        import boto3
        _secrets = boto3.client("secretsmanager")
    return _secrets


def credentials() -> Credentials:
    value = secrets().get_secret_value(SecretId=os.environ["CIN7_SECRET_ARN"])["SecretString"]
    return Credentials.from_secret_string(value)


def locations() -> list[str]:
    raw = os.environ.get("STOCK_LOCATIONS")
    return list(json.loads(raw)) if raw else list(cin7_stock.LOCATIONS)


def nightly(event, _context=None, *, client: Cin7Client | None = None, now: datetime | None = None):
    creds = credentials()
    if not creds.configured:
        log.info(json.dumps({"stockRecon": "not_configured"}))
        return {"status": "not_configured"}
    now = now or datetime.now(timezone.utc)
    locs = locations()
    levels = cin7_stock.snapshot(client or Cin7Client(creds), locs)
    db = database()
    saved = stock_repo.save_snapshot(db, levels, now, locations=locs)
    out = stock_repo.nightly(db, date.fromisoformat(saved["businessDate"]))
    brief = {"stockRecon": "ok", "cin7Account": creds.account_id, **saved,
             "firstLook": {k: v for k, v in out["firstLook"].items() if k not in ("statuses", "quarantine")},
             "confirm": None if out["confirm"] is None else
             {k: v for k, v in out["confirm"].items() if k not in ("statuses", "quarantine")}}
    log.info(json.dumps(brief, default=str))
    return {"status": "ok", **saved, "firstLook": out["firstLook"], "confirm": out["confirm"]}


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def _day(text: str | None) -> date:
    return date.fromisoformat(str(text or "").strip())


def api(event, _context=None):
    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    query = event.get("queryStringParameters") or {}
    if route not in ("GET /inventory/reconciliation/{date}", "GET /inventory/{sku}/reorder"):
        return _resp(404, {"errors": [f"no route {route}"]})
    try:
        if route == "GET /inventory/reconciliation/{date}":
            day = _day(params.get("date"))
        else:
            day = _day(query["asOf"]) if query.get("asOf") else datetime.now(timezone.utc).date()
    except ValueError:
        return _resp(400, {"errors": ["dates are YYYY-MM-DD"]})
    try:
        if route == "GET /inventory/reconciliation/{date}":
            return _resp(200, stock_repo.reconciliation(database(), day))
        return _resp(200, stock_repo.reorder_view(database(), params.get("sku") or "", day))
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except ValueError as e:                     # not enough history to compute a reorder point
        return _resp(422, {"errors": [str(e)]})
