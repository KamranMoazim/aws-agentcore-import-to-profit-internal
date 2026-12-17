"""Workflow step: match every line of the documents just stored to our SKUs.

Input is the Map's output, one summary per document, like CrossCheck. Duplicates are matched
again (a resend picks up mappings confirmed since). Each line becomes exact, suggested or
unknown in master.item_match. This function cannot confirm anything: it has no route to the
item API, and items_repo.confirm refuses a caller that is not a person.
"""
from __future__ import annotations

from db import items_repo
from db.runtime import data_api_from_env
from integrations import titan

_db = None
_embedder = None
MATCHED = ("extracted", "needs_review", "duplicate")


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def embedder():
    global _embedder
    if _embedder is None:
        _embedder = titan.from_env()
    return _embedder


def handler(event, _context=None):
    docs = [int(d["documentId"]) for d in event.get("documents") or []
            if d.get("status") in MATCHED and d.get("documentId") is not None]
    out: dict = {"documents": {}, "totals": {"exact": 0, "suggested": 0, "unknown": 0, "usable": 0}}
    for doc in docs:
        summary = items_repo.match_document(database(), embedder(), doc)
        if summary is None:
            continue
        out["documents"][str(doc)] = summary
        for k in out["totals"]:
            out["totals"][k] += summary[k]
    return out
