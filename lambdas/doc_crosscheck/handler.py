"""After every document in a file is stored, re-run the checks that span documents.

Input is the workflow's Map output: one summary per document. Failures are skipped. For the
rest, duplicates included (sending a file again is how a person asks for a re-check), the
checks are recomputed from the database, so the invoice and the packing list may arrive in any
order and in separate emails.
"""
from __future__ import annotations

from db import packing_repo
from db.runtime import data_api_from_env

_db = None
CHECKED = ("extracted", "needs_review", "duplicate")


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def handler(event, _context=None):
    docs = [int(d["documentId"]) for d in event.get("documents") or []
            if d.get("status") in CHECKED and d.get("documentId") is not None]
    if not docs:
        return {"pos": {}, "shipments": {}}
    return packing_repo.refresh(database(), docs)
