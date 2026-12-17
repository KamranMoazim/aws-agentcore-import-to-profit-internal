"""Decision records: what was proposed or decided, on what evidence, chained by hash.

A record's hash covers its canonical body and the hash of the record before it. Change one byte
of any record, or take one out, and every hash after it stops matching. The database refuses
updates and deletes; the chain is how an auditor checks that it did.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

GENESIS = "0" * 64


def canonical(body: dict) -> bytes:
    """One byte string per body: sorted keys, no spaces, UTF-8, datetimes as ISO strings."""
    def default(o):
        if isinstance(o, datetime):
            return o.isoformat()
        raise TypeError(f"{type(o).__name__} is not part of a decision record")
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=default).encode("utf-8")


def chain_hash(prev_hash: str, body: dict) -> str:
    return hashlib.sha256(prev_hash.encode("ascii") + b"\n" + canonical(body)).hexdigest()


def first_break(records: list[dict]) -> int | None:
    """Index of the first record whose hash or link does not match, or None if the chain holds.

    `records` are rows in id order with `prev_hash`, `hash` and `body`.
    """
    prev = GENESIS
    for i, r in enumerate(records):
        if r["prev_hash"] != prev or chain_hash(prev, r["body"]) != r["hash"]:
            return i
        prev = r["hash"]
    return None


def proposal_body(*, exception: dict, resolution: str, details: dict, reasoning: str, evidence: list[str],
                  actor: str, model_id: str, at: datetime, left_for_approver: list[str] | None = None) -> dict:
    """The hashed content of an agent's proposal: enough for an auditor to see what it saw and said."""
    return {"kind": "proposal", "exceptionId": exception["id"], "exceptionType": exception["type"],
            "exceptionStatus": exception["status"], "resolution": resolution, "details": details,
            "reasoning": reasoning.strip(), "evidence": sorted(set(evidence)),
            "leftForApprover": sorted(left_for_approver or []), "actor": actor,
            "model": model_id, "at": at}
