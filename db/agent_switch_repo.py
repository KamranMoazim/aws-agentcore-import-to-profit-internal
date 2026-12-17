"""Day 29: find what agents are holding and give it to people. The rules are in
truemargin.agent_switch.handoff; this applies them through the exception lifecycle, one row at a time."""
from __future__ import annotations

from datetime import datetime

from db import exceptions_repo, triage_repo
from db.executor import Executor
from truemargin.agent_switch import handoff

_LAST = """
    SELECT e.id, e.type, e.status, e.owner_role, e.evidence,
           ev.id AS last_event_id, ev.actor AS last_actor, ev.actor_kind AS last_actor_kind,
           ev.action AS last_action, ev.details AS last_details
    FROM ops.exception e
    JOIN LATERAL (SELECT x.id, x.actor, x.actor_kind, x.action, x.details FROM ops.exception_event x
                  WHERE x.exception_id = e.id ORDER BY x.id DESC LIMIT 1) ev ON true
"""


def _row(r: dict) -> dict:
    out = exceptions_repo._row(r)
    if isinstance(out.get("last_details"), str):
        import json
        out["last_details"] = json.loads(out["last_details"])
    return out


def held_by_agents(db: Executor) -> list[dict]:
    """Open exceptions whose last event is an agent's, oldest id first."""
    rows = db.execute(_LAST + """
        WHERE e.status IN ('open', 'waiting', 'proposed', 'awaiting_approval') AND ev.actor_kind = 'agent'
        ORDER BY e.id""")
    return [{"exceptionId": r["id"], "type": r["type"], "status": r["status"], "ownerRole": r["owner_role"]}
            for r in map(_row, rows)]


def _agent_event(db: Executor, row: dict) -> dict:
    """The agent's last event, with the evidence its decision record cites when it was a proposal."""
    det = dict(row.get("last_details") or {})
    rec_id = det.get("decisionRecordId")
    if rec_id is not None:
        for rec in triage_repo.records(db, row["id"]):
            if rec["id"] == rec_id:
                det["evidence"] = list(rec["evidence"] or [])
    return {"actor": row["last_actor"], "details": det}


def hand_to_owner(db: Executor, exception_id: int, reason: str, now: datetime | None = None) -> dict:
    """Apply handoff.plan to one exception. Safe to repeat: once a person or the drain has acted, it
    is no longer with an agent and nothing happens."""
    rows = [_row(r) for r in db.execute(_LAST + " WHERE e.id = :i", {"i": exception_id})]
    if not rows:
        raise exceptions_repo.NotFound(f"exception {exception_id} not found")
    row = rows[0]
    if row["last_actor_kind"] != "agent":
        return {"exceptionId": exception_id, "owner": handoff.owner_of(row), "changed": False,
                "evidence": [], "status": row["status"]}
    p = handoff.plan(row, _agent_event(db, row), reason)
    status = row["status"]
    for ev in p["events"]:
        status = exceptions_repo.act(db, exception_id, ev, handoff.ACTOR, now)["status"]
    return {"exceptionId": exception_id, "owner": p["owner"], "changed": bool(p["events"]),
            "evidence": p["evidence"], "status": status}


def still_unowned(db: Executor, ids: list[int]) -> list[int]:
    if not ids:
        return []
    rows = [_row(r) for r in db.execute(_LAST + " WHERE e.id = ANY(CAST(:ids AS bigint[]))",
                                        {"ids": "{" + ",".join(str(int(i)) for i in ids) + "}"})]
    missing = sorted(set(int(i) for i in ids) - {r["id"] for r in rows})
    return sorted(missing + handoff.unowned(rows))


def note_drained(db: Executor, exception_id: int, agent: str, asked_by: str | None) -> dict:
    """A worker found drain on after the ask was queued: say so on the exception; nothing ran."""
    from db.agent_switch_aws import MESSAGE
    from truemargin.exceptions import lifecycle
    exceptions_repo.act(db, exception_id, lifecycle.Event(
        "comment", note=MESSAGE, details={"drain": True, "agent": agent, "askedBy": asked_by}), handoff.ACTOR)
    return {"exceptionId": exception_id, "commented": True, "drained": True}
