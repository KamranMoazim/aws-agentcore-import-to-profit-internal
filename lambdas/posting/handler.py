"""Posting Lambda: EventBridge -> SQS -> here, one message at a time.

An event whose earlier events haven't posted yet (a receipt before the loading) goes back to
the queue and is tried again after the visibility timeout. An event that can never post (a
missing field, an unknown type, a key reused with other content) becomes an exception for the
controller and is not retried. Anything else fails the message, and after enough tries the
queue moves it to its dead-letter queue.
"""
from __future__ import annotations

import json
import logging

from db import ledger_repo, posting_repo
from db.runtime import data_api_from_env
from truemargin import ledger, posting

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None

PERMANENT = (ledger.Invalid, ledger.Unbalanced, posting.Unsupported, posting.EventReused, ledger_repo.KeyReused,
             ledger_repo.Refused)


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def handle(db, envelope: dict) -> str:
    """Returns "posted", "replayed", "waiting" or "refused"."""
    try:
        event = posting.Event.from_eventbridge(envelope)
    except (posting.Unsupported, KeyError) as e:
        log.warning("not a TrueMargin event: %s", e)
        return "refused"
    try:
        posted = posting_repo.post_event(db, event)
    except posting.NotReady as e:
        log.info("waiting: %s %s: %s", event.type, event.id, e)
        return "waiting"
    except PERMANENT as e:
        log.warning("refused: %s %s: %s", event.type, event.id, e)
        posting_repo.raise_exception(db, event, str(e))
        return "refused"
    log.info("%s %s -> entry #%s%s", event.type, event.id, posted.entry_id, " (replay)" if posted.replayed else "")
    return "replayed" if posted.replayed else "posted"


def handler(event, _context=None):
    failures = []
    db = database()
    for record in event.get("Records", []):
        if handle(db, json.loads(record["body"])) == "waiting":
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
