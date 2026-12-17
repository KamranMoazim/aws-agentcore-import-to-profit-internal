"""FX revaluation Lambda: revalue open yuan payables at a month end.

EventBridge Scheduler calls it on the 1st of each month for the month that just ended.
{"month_end": "2026-10-31"} revalues a given month (a rerun is answered from the entry's key).
Nothing is paid or sent: it posts one journal entry per revalued account.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone

from db import fx_repo
from db.runtime import data_api_from_env
from integrations.frankfurter.client import FrankfurterClient
from truemargin import fx

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def run(db, client, event: dict, today: date) -> dict:
    on = date.fromisoformat(event["month_end"]) if event.get("month_end") else fx.previous_month_end(today)
    done = fx_repo.revalue(db, on, client)
    for r in done:
        log.info("revalued %s at %s: %s (ECB %s) -> %s%s", r.account, r.month_end, r.rate.rate, r.rate.rate_date,
                 f"entry #{r.entry_id}" if r.entry_id else "nothing moved", " (replay)" if r.replayed else "")
    return {"month_end": on.isoformat(),
            "accounts": [{"account": r.account, "rate": str(r.rate.rate), "rate_date": r.rate.rate_date.isoformat(),
                          "entry_id": r.entry_id, "replayed": r.replayed} for r in done]}


def handler(event, _context=None):
    return run(database(), FrankfurterClient(), event or {}, datetime.now(timezone.utc).date())
