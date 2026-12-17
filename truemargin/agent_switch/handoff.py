"""Day 29: what drain does to an exception an agent was holding. Pure; db/agent_switch_repo applies it.

An exception is "with an agent" when it is still open and the last thing that happened to it was
an agent's: a triage comment, a letter agent's note, a proposal nobody has looked at yet. Drain
gives it back to its owner, keeps what the agent cited as evidence, and says why in the timeline.

  proposed             withdraw (back to open, in the owner's queue), then the note
  open, waiting        the note; the status does not change
  awaiting_approval    nothing: day 24's workflow already waits for a person with a task token
"""
from __future__ import annotations

from truemargin.exceptions import lifecycle, taxonomy

ACTOR = lifecycle.Actor("system:agent-switch", "system")
LEAVE_ALONE = ("awaiting_approval",)


def owner_of(row: dict) -> str:
    """The row's owner if it names a real role, otherwise the type's owner; never nobody."""
    if row.get("owner_role") in taxonomy.ROLES:
        return row["owner_role"]
    t = taxonomy.BY_CODE.get(row.get("type") or "") or taxonomy.BY_CODE["unclassified"]
    return t.owner


def evidence_of(row: dict, agent_event: dict | None) -> list[str]:
    """What the person needs to decide without the agent: the exception's own evidence keys and every
    ref the agent's last event cited, in order, once each."""
    refs: list[str] = []
    for k, v in sorted((row.get("evidence") or {}).items()):
        refs.append(f"{k}:{v}" if not isinstance(v, (dict, list)) else k)
    det = (agent_event or {}).get("details") or {}
    for r in det.get("evidence") or []:
        refs.append(str(r))
    seen, out = set(), []
    for r in refs:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def plan(row: dict, agent_event: dict | None, reason: str) -> dict:
    """{'events': [lifecycle.Event, ...], 'owner': role, 'evidence': [...]} for one held exception."""
    owner = owner_of(row)
    evidence = evidence_of(row, agent_event)
    if row["status"] in LEAVE_ALONE or row["status"] not in lifecycle.OPEN_STATUSES:
        return {"events": [], "owner": owner, "evidence": evidence, "skipped": row["status"]}
    who = (agent_event or {}).get("actor") or "an agent"
    note = (f"Agents are stopped: {reason.strip() or 'no reason given'}. This was with {who}; "
            f"it is with {owner} now. What the agent said stays above as evidence, not as a decision.")
    details = {"drain": True, "owner": owner, "evidence": evidence, "agent": who}
    events = []
    if row["status"] == "proposed":
        events.append(lifecycle.Event("withdraw", note="Withdrawn while agents are stopped; the owner decides.",
                                      details={"drain": True}))
    events.append(lifecycle.Event("comment", note=note, details=details))
    return {"events": events, "owner": owner, "evidence": evidence}


def unowned(rows: list[dict]) -> list[int]:
    """Ids of open exceptions with no owner a person holds, or still last touched by an agent."""
    return [r["id"] for r in rows
            if r["status"] in lifecycle.OPEN_STATUSES and r["status"] not in LEAVE_ALONE
            and (r.get("owner_role") not in taxonomy.ROLES or r.get("last_actor_kind") == "agent")]
