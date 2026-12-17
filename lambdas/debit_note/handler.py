"""The debit note workflow's steps (day 13). The system's side only: it drafts, waits, escalates
and settles. It never decides: this function's role has no states:SendTaskSuccess, so it
cannot resume its own wait. A person does that through the debit note API.

    {"action": "draft",    "varianceKey": "PO-1042:2:quantity_short"}
    {"action": "await",    "noteNumber": "DN-2026-0001", "token": "<task token>"}
    {"action": "escalate", "noteNumber": "DN-2026-0001"}
    {"action": "settle",   "noteNumber": "DN-2026-0001"}
    {"action": "rejected", "noteNumber": "DN-2026-0001"}
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

from db import claims_repo
from db.runtime import data_api_from_env

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None
_s3 = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def store_pdf(key: str, data: bytes) -> None:
    """Keyed by the file's own hash, written once: a retry finds it already there."""
    try:
        s3().put_object(Bucket=os.environ["NOTES_BUCKET"], Key=key, Body=data, ContentType="application/pdf",
                        IfNoneMatch="*")
    except s3().exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "ConditionalRequestConflict"):
            raise


def _today():
    return datetime.now(timezone.utc).date()


def handler(event, _context=None):
    action = event.get("action")
    db = database()
    if action == "draft":
        out = claims_repo.draft(db, event["varianceKey"], issue_date=_today(), store_pdf=store_pdf)
    elif action == "await":
        out = claims_repo.await_decision(db, event["noteNumber"], event["token"])
    elif action == "escalate":
        out = claims_repo.escalate(db, event["noteNumber"])
    elif action == "settle":
        out = claims_repo.settle(db, event["noteNumber"], store_pdf=store_pdf, on=_today())
    elif action == "rejected":
        out = claims_repo.rejected(db, event["noteNumber"], on=_today())
    else:
        raise ValueError(f"unknown action {action!r}")
    log.info(json.dumps({"action": action, **{k: v for k, v in out.items() if k != "event"}}, default=str))
    return out
