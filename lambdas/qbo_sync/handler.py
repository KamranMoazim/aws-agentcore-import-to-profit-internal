"""QuickBooks sync Lambda: summarize the books per day, then send what QuickBooks doesn't have.

EventBridge Scheduler calls it every hour. Each run:

    1. builds outbox rows for every ledger entry dated before today (New York time) that no
       summary has claimed yet, one journal per day;
    2. sends the rows not yet in QuickBooks, oldest first. A row whose last call timed out is
       looked up by DocNumber first, and resent with the same requestid only if it isn't there.

{"start": "2026-12-01", "by": "<name>"} sets the go-live date once: QuickBooks already holds
everything dated before it. Nothing is summarized or sent until it is set.
{"release": "TM-20261130-01"} sends a held journal again after a person has dealt with it.
{"through": "2026-12-28"} builds up to a date other than yesterday (a backfill).

Until the QuickBooks secret holds real keys and a refresh token, a run builds the outbox and
stops before calling QuickBooks, and says so. The concurrency is one, so only one run can
refresh the rotating refresh token at a time.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db import qbo_sync_repo
from db.runtime import data_api_from_env
from integrations.quickbooks.client import NotConfigured, QuickBooks, SecretsManagerStore

log = logging.getLogger()
log.setLevel(logging.INFO)

try:
    BUSINESS_TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:          # no tz database in the image: Eastern Standard Time is close enough for "yesterday"
    BUSINESS_TZ = timezone(timedelta(hours=-5))

_db = None
_qbo = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def quickbooks() -> QuickBooks:
    global _qbo
    if _qbo is None:
        import boto3
        _qbo = QuickBooks(SecretsManagerStore(boto3.client("secretsmanager"), os.environ["QBO_SECRET_ARN"]))
    return _qbo


def run(db, qbo: QuickBooks, event: dict, today: date) -> dict:
    if event.get("start"):
        if not str(event.get("by", "")).strip():
            raise ValueError("say who set the go-live date: {\"start\": \"2026-12-01\", \"by\": \"<name>\"}")
        qbo_sync_repo.start(db, date.fromisoformat(event["start"]), str(event["by"]))
    if event.get("release"):
        released = qbo_sync_repo.release(db, str(event["release"]))
        log.info("release %s: %s", event["release"], released)
        if not released:
            return {"released": False, "reason": "no held journal with that number"}
    through = date.fromisoformat(event["through"]) if event.get("through") else today - timedelta(days=1)
    if through >= today:
        raise ValueError("only days that are over are summarized")
    built = qbo_sync_repo.build(db, through)
    if built.not_started:
        return {"skipped": "no go-live date yet: invoke with {\"start\": \"YYYY-MM-DD\", \"by\": \"<name>\"}"}
    out: dict = {"through": through.isoformat(), "written": built.written}
    if built.before_start:
        out["before_start"] = built.before_start
    if built.blocked:
        out["blocked"] = built.blocked
    try:
        sent = qbo_sync_repo.send(db, qbo)
    except NotConfigured as e:
        log.warning("%s", e)
        out["skipped"] = "QuickBooks is not connected yet"
        return out
    out.update(sent.as_dict())
    log.info("qbo sync through %s: written %s, created %s, found %s, unknown %s, held %s, failed %s %s",
             through, len(built.written), len(sent.created), len(sent.found), len(sent.unknown), len(sent.held),
             len(sent.failed), sent.stopped)
    return out


def handler(event, _context=None):
    return run(database(), quickbooks(), event or {}, datetime.now(BUSINESS_TZ).date())
