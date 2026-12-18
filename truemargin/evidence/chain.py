"""Check the decision log's hash chain, the way an auditor would: from the rows alone.

Module 5 (day 22, truemargin/triage/decision_record.py and db/triage_repo.append) writes
ops.decision_record as one chain in id order:

    hash = sha256( prev_hash (64 hex, ASCII) + "\\n" + canonical(sealed) )
    sealed = {"v": 2, "exceptionId", "kind", "actor", "actorKind", "evidence" (sorted, unique), "body"}
    canonical(x) = JSON, keys sorted, separators (",", ":"), UTF-8, datetimes as ISO text
    the first record's prev_hash is 64 zeros

This file computes the same hash independently (a test ties it to module 5's function), so the
check does not trust the code it is checking. It says *what* is wrong, not just *that*:

  content_changed   the row's stored hash does not match its content (a field was edited)
  record_missing    prev_hash names a hash no row has: a row before it was deleted, or rewritten
  out_of_order      prev_hash names a row that exists but is not the one before it
  column_differs    a column the hash does not cover disagrees with the same fact inside the body
  anchor_*          the head recorded in last month's evidence pack is gone or changed

What the chain cannot show on its own: the newest rows removed (the chain just ends earlier), or
every row rewritten with fresh hashes. That is what the anchor is for: each month's pack stores the
head (id, hash, count) in a bucket nobody can delete from, and next month's check starts there.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime

GENESIS = "0" * 64

# Columns of ops.decision_record outside the hashed body, and where the body may repeat them.
COLUMNS = ("exception_id", "kind", "actor", "actor_kind", "evidence", "created_at")
BODY_KEYS = {
    "exception_id": ("exceptionId",),
    "kind": ("kind",),
    "actor": ("actor", "decidedBy"),
    "actor_kind": (),
    "evidence": ("evidence",),
    "created_at": ("at",),
}


def canonical(body: dict) -> bytes:
    def default(o):
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        raise TypeError(f"{type(o).__name__} cannot be in a decision record")
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=default).encode("utf-8")


def record_hash(prev_hash: str, payload: dict) -> str:
    return hashlib.sha256(prev_hash.encode("ascii") + b"\n" + canonical(payload)).hexdigest()


# Columns the hash itself covers (with the body), so editing one breaks the chain.
SEALED = ("exception_id", "kind", "actor", "actor_kind", "evidence")


def sealed(r: dict) -> dict:
    """The hashed content of a row, written out here again so the check doesn't trust module 5's code."""
    return {"v": 2, "exceptionId": int(r["exception_id"]), "kind": r["kind"], "actor": r["actor"],
            "actorKind": r["actor_kind"], "evidence": sorted(set(r.get("evidence") or [])), "body": r["body"]}


@dataclass(frozen=True)
class Anchor:
    """The head of the chain as one month's pack saw it."""
    record_id: int
    hash: str
    count: int

    def as_dict(self) -> dict:
        return {"recordId": self.record_id, "hash": self.hash, "count": self.count}

    @staticmethod
    def from_dict(d: dict) -> "Anchor":
        return Anchor(int(d["recordId"]), str(d["hash"]), int(d["count"]))


@dataclass(frozen=True)
class Finding:
    record_id: int | None
    kind: str
    message: str

    def as_dict(self) -> dict:
        return {"recordId": self.record_id, "kind": self.kind, "message": self.message}


@dataclass
class Report:
    records: int
    head: Anchor | None
    findings: list[Finding] = field(default_factory=list)
    uncovered: dict[str, dict[str, int]] = field(default_factory=dict)   # kind -> column -> rows

    @property
    def intact(self) -> bool:
        return not self.findings

    def as_dict(self) -> dict:
        return {"records": self.records, "intact": self.intact,
                "head": self.head.as_dict() if self.head else None,
                "findings": [f.as_dict() for f in self.findings],
                "notCoveredByHash": self.uncovered,
                "definition": "sha256(prev_hash + '\\n' + canonical JSON of {v: 2, exceptionId, kind, actor, "
                              "actorKind, evidence, body}); genesis 64 zeros"}


def _iso(v) -> str:
    if isinstance(v, datetime):
        return v.isoformat()
    return str(v)


def _same_time(a, b) -> bool:
    try:
        da = a if isinstance(a, datetime) else datetime.fromisoformat(str(a))
        db = b if isinstance(b, datetime) else datetime.fromisoformat(str(b))
        return da == db
    except ValueError:
        return _iso(a) == _iso(b)


def _column_checks(r: dict) -> tuple[list[Finding], list[str]]:
    """Compare each column with the body where the body repeats it; list the columns it doesn't."""
    body, out, uncovered = r["body"], [], []
    for col in COLUMNS:
        keys = [k for k in BODY_KEYS[col] if k in body]
        if not keys or col not in r:
            if col not in SEALED:
                uncovered.append(col)
            continue
        val, inner = r[col], body[keys[0]]
        if col == "evidence":
            same = sorted(set(val or [])) == sorted(set(inner or []))
        elif col == "created_at":
            same = _same_time(val, inner)
        else:
            same = str(val) == str(inner)
        if not same:
            out.append(Finding(r["id"], "column_differs",
                               f"{col} is {val!r} but the hashed body says {inner!r}"))
    return out, uncovered


def verify(records: list[dict], anchor: Anchor | None = None) -> Report:
    """`records`: every row of ops.decision_record in id order, with id, prev_hash, hash, body and
    the columns in COLUMNS. `anchor`: the head from last month's pack, if there was one."""
    by_hash = {r["hash"]: r["id"] for r in records}
    rep = Report(len(records), Anchor(records[-1]["id"], records[-1]["hash"], len(records)) if records else None)
    prev = GENESIS
    for r in records:
        if r["prev_hash"] != prev:
            if r["prev_hash"] in by_hash:
                rep.findings.append(Finding(r["id"], "out_of_order",
                                            f"links to record {by_hash[r['prev_hash']]}, not to the record before it"))
            else:
                rep.findings.append(Finding(r["id"], "record_missing",
                                            "links to a hash no record has: a record before it was removed or rewritten"))
        if record_hash(r["prev_hash"], sealed(r)) != r["hash"]:
            rep.findings.append(Finding(r["id"], "content_changed",
                                        "its content no longer gives its stored hash: it was edited after it was written"))
        cols, uncovered = _column_checks(r)
        rep.findings += cols
        kind = str(r.get("kind", "?"))
        for col in uncovered:
            rep.uncovered.setdefault(kind, {}).setdefault(col, 0)
            rep.uncovered[kind][col] += 1
        prev = r["hash"]
    if anchor is not None:
        at = next((r for r in records if r["id"] == anchor.record_id), None)
        if at is None:
            rep.findings.append(Finding(anchor.record_id, "anchor_missing",
                                        "last month's head is no longer in the log"))
        elif at["hash"] != anchor.hash:
            rep.findings.append(Finding(anchor.record_id, "anchor_changed",
                                        "last month's head has a different hash now: the chain was rewritten"))
        if len(records) < anchor.count:
            rep.findings.append(Finding(None, "anchor_missing",
                                        f"{anchor.count} records last month, {len(records)} now"))
    rep.uncovered = {k: dict(sorted(v.items())) for k, v in sorted(rep.uncovered.items())}
    return rep
