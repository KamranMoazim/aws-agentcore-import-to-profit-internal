"""FX rates Lambda: fetch ECB USD/CNY reference rates from Frankfurter into master.fx_rate.

EventBridge Scheduler calls it on weekdays after the ECB publishes. With no input it fetches
the last LOOKBACK days, so a missed day fills itself in. {"from": "2026-10-01", "to": "2026-12-31"}
backfills a range (the first deploy, or after an outage).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from db import fx_repo
from db.runtime import data_api_from_env
from integrations.frankfurter.client import FrankfurterClient

log = logging.getLogger()
log.setLevel(logging.INFO)

LOOKBACK = 7
QUOTES = ("CNY",)
MAX_RANGE_DAYS = 400

_db = None
_client = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def client() -> FrankfurterClient:
    global _client
    if _client is None:
        _client = FrankfurterClient()
    return _client


def run(db, fx: FrankfurterClient, event: dict, today: date) -> dict:
    end = date.fromisoformat(event["to"]) if event.get("to") else today
    start = date.fromisoformat(event["from"]) if event.get("from") else end - timedelta(days=LOOKBACK)
    if end < start or (end - start).days > MAX_RANGE_DAYS:
        raise ValueError(f"fetch at most {MAX_RANGE_DAYS} days, oldest first: {start} to {end}")
    out = {"from": start.isoformat(), "to": end.isoformat(), "inserted": 0, "already": 0, "conflicts": []}
    for quote in QUOTES:
        stored = fx_repo.store(db, fx.rates(start, end, quote=quote))
        out["inserted"] += stored.inserted
        out["already"] += stored.already
        out["conflicts"] += stored.conflicts
    log.info("fx rates %s to %s: %s new, %s already stored, %s conflicts", start, end, out["inserted"],
             out["already"], len(out["conflicts"]))
    return out


def handler(event, _context=None):
    return run(database(), client(), event or {}, datetime.now(timezone.utc).date())
