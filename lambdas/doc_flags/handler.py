"""RaiseFlags: the last step of the document workflow (day 5).

Every check the earlier steps stored becomes an exception row a named person owns
(db/flags_repo.py, truemargin/flags.py). Exceptions that are new go on EventBridge, one
event each, so later days (the inbox on day 21, the triage agent on day 22) can react without
polling. The event carries ids and the type, never document text or bank values.
"""
from __future__ import annotations

import json
import os

from db import flags_repo
from db.runtime import data_api_from_env

SOURCE = "truemargin.exceptions"
DETAIL_TYPE = "Exception raised"
CHECKED = ("extracted", "needs_review", "duplicate")

_db = None
_events = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def events():
    global _events
    if _events is None:
        import boto3
        _events = boto3.client("events")
    return _events


def entries(raised, bus: str) -> list[dict]:
    return [{"Source": SOURCE, "DetailType": DETAIL_TYPE, "EventBusName": bus,
             "Detail": json.dumps(f.event_detail(), sort_keys=True),
             "Resources": []} for f in raised]


def put_all(client, items: list[dict]) -> int:
    """PutEvents takes ten entries a call and can fail some of them; retry only the failed ones once."""
    failed = 0
    for i in range(0, len(items), 10):
        batch = items[i:i + 10]
        resp = client.put_events(Entries=batch)
        if resp.get("FailedEntryCount"):
            retry = [e for e, r in zip(batch, resp["Entries"]) if r.get("ErrorCode")]
            again = client.put_events(Entries=retry)
            failed += again.get("FailedEntryCount", 0)
    return failed


def handler(event, _context=None):
    docs = [int(d["documentId"]) for d in event.get("documents") or []
            if d.get("status") in CHECKED and d.get("documentId") is not None]
    if not docs:
        return {"raised": [], "open": 0, "cleared": []}
    result = flags_repo.raise_for_documents(database(), docs)
    failed = put_all(events(), entries(result["raised"], os.environ.get("EVENT_BUS_NAME", "default")))
    if failed:
        # The rows are stored; a person still sees them in the queue. Fail the step so the run shows it.
        raise RuntimeError(f"{failed} exception events could not be put on EventBridge")
    return {"raised": [f.exception_key for f in result["raised"]], "open": len(result["open"]),
            "cleared": result["cleared"]}
