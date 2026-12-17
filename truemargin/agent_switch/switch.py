"""Day 29: the drain flag, and who may pull the switch and who may put it back.

The switch has two halves. The stop is Cedar (fleet.py): it denies every tool call at the Gateways.
Drain is one AppConfig feature flag, `drain_agents`, read by the code that would start an agent:
while it is on, nothing asks an agent, and anything an agent was holding goes to its owner.

Stopping is cheap and safe, so any one person on the inbox may do it, alone, at any hour: the cost
of a wrong stop is a slower afternoon. Restarting is the risky direction, so it takes two different
people, one of them the controller, and a short checklist that has to be true, not just ticked.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from truemargin.exceptions import taxonomy

FLAG = "drain_agents"
FLAG_DESCRIPTION = "While enabled, no code starts an agent; agent work goes to its owner with its evidence."

# What has to be true before agents come back, each checked by the game day, not taken on trust.
RESTART_CHECKS: dict[str, str] = {
    "cause_known": "someone can say in one sentence why the agents were stopped, and that it is fixed",
    "evals_pass": "day 27's eval gate passes on the agent versions that will run",
    "gateways_enforce": "every agent Gateway's policy engine is in ENFORCE, so the next stop bites",
    "backlog_owned": "every exception the drain handed over has an owner, and none is still with an agent",
}


def hosted_content(drain: bool, reason: str = "") -> dict:
    """The AWS.AppConfig.FeatureFlags document: one flag, its value, and why, which travels with it
    so the drain can write it on every exception it hands over."""
    return {"version": "1",
            "flags": {FLAG: {"name": FLAG, "description": FLAG_DESCRIPTION,
                             "attributes": {"reason": {"constraints": {"type": "string", "maxLength": 300}}}}},
            "values": {FLAG: {"enabled": bool(drain), "reason": reason.strip()[:300]}}}


def _load(config) -> dict:
    return config if isinstance(config, dict) else json.loads(config or b"")


def drained(config: bytes | str | dict | None) -> bool:
    """What GetLatestConfiguration returned for the profile -> is drain on.

    AppConfig serves feature flags as {"drain_agents": {"enabled": true}}. Anything we can't read
    counts as drained: a switch that fails open is not a switch.
    """
    try:
        value = _load(config)[FLAG]["enabled"]
    except (ValueError, KeyError, TypeError):
        return True
    return value is not False


def reason(config) -> str:
    try:
        return str(_load(config)[FLAG].get("reason") or "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return "the agent switch could not be read"


@dataclass(frozen=True)
class Person:
    id: str
    roles: tuple[str, ...]

    @property
    def is_controller(self) -> bool:
        return "controller" in self.roles


def may_stop(p: Person) -> bool:
    return bool(set(p.roles) & set(taxonomy.ROLES))


def stop_refusals(p: Person, reason: str) -> list[str]:
    out = []
    if not may_stop(p):
        out.append("only someone who works the inbox may stop the agents")
    if not reason.strip():
        out.append("say why, in a sentence; it goes on every exception the drain hands over")
    return out


def restart_refusals(requested_by: Person, approved_by: Person, checks: dict[str, bool]) -> list[str]:
    """Empty when the agents may come back."""
    out = []
    if requested_by.id == approved_by.id:
        out.append("a restart takes two different people")
    if not (requested_by.is_controller or approved_by.is_controller):
        out.append("one of the two must be the controller")
    for p in (requested_by, approved_by):
        if not may_stop(p):
            out.append(f"{p.id} does not work the inbox")
    for name, why in RESTART_CHECKS.items():
        if checks.get(name) is not True:
            out.append(f"not yet: {why}")
    return out
