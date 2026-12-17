"""HTS sync: refresh the General rate of every HTS number our SKUs are classified under.

EventBridge Scheduler runs it weekly; the HTS is revised a few times a year and a change shows
up as a closed row and a new one in master.hts_rate. {"effectiveFrom": "2026-01-01"} sets the
first day of the rows it adds (the revision's date), which otherwise is the day it ran.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone

from db import duty_repo
from db.runtime import data_api_from_env
from integrations.http import HttpError
from integrations.usitc.client import HtsApiError, HtsClient

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None


def handler(event, _context=None, *, db=None, client: HtsClient | None = None, today: date | None = None):
    global _db
    if db is None:
        if _db is None:
            _db = data_api_from_env()
        db = _db
    client = client or HtsClient()
    today = today or datetime.now(timezone.utc).date()
    try:
        effective = date.fromisoformat((event or {}).get("effectiveFrom") or today.isoformat())
    except ValueError:
        return {"error": "effectiveFrom must be YYYY-MM-DD"}
    numbers = [r["hts_code"] for r in db.execute(
        "SELECT DISTINCT hts_code FROM master.sku WHERE hts_code IS NOT NULL AND active ORDER BY hts_code")]
    lines, failed = [], {}
    for n in numbers:
        try:
            lines.append(client.line(n))
        except (HtsApiError, HttpError) as e:
            failed[n] = str(e)[:200]
    stored = duty_repo.store_lines(db, lines, effective_from=effective, retrieved_on=today)
    if failed:
        log.warning("HTS lines not refreshed: %s", failed)
    return {"numbers": len(numbers), "added": stored.added, "changed": stored.changed,
            "unchanged": len(stored.unchanged), "failed": failed}
