"""Day 29: the steps of the drain workflow (truemargin-agent-drain), one action per state.

    {"action": "switch"}                          -> {"drained": bool, "reason": "..."}
    {"action": "find", "reason": "..."}           -> {"items": [{exceptionId, type, status, ownerRole, reason}]}
    {"action": "handoff", "exceptionId": n, "reason": "..."}
                                                  -> {exceptionId, owner, changed, evidence, status}
    {"action": "verify", "held": [{exceptionId}]} -> {"unowned": [...], "allOwned": bool}

The workflow runs on a schedule and when someone pulls the switch. With drain off it reads the flag
and stops; with it on it hands every exception an agent was holding to its owner, then checks that
none is left with an agent or without an owner.
"""
from __future__ import annotations

from db import agent_switch_aws, agent_switch_repo
from db.runtime import data_api_from_env

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def handler(event, _context=None, *, db=None):
    action = event.get("action")
    if action == "switch":
        drained = agent_switch_aws.agents_drained()
        return {"drained": drained, "reason": agent_switch_aws.drain_reason() if drained else ""}
    db = db or database()
    if action == "find":
        reason = event.get("reason") or "drain mode is on"
        return {"items": [{**i, "reason": reason} for i in agent_switch_repo.held_by_agents(db)]}
    if action == "handoff":
        reason = event.get("reason") or "drain mode is on"
        return agent_switch_repo.hand_to_owner(db, int(event["exceptionId"]), reason)
    if action == "verify":
        ids = [int(i["exceptionId"]) for i in event.get("held") or []]        # everything found, handed or not
        unowned = agent_switch_repo.still_unowned(db, ids)
        return {"unowned": unowned, "allOwned": not unowned}
    raise ValueError(f"unknown action {action!r}")
