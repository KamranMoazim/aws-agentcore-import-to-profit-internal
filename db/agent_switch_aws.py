"""Day 29: is drain on? One call that every agent-starting Lambda makes before it asks an agent.

The flag lives in AppConfig (truemargin_stack/agent_switch.py). The Lambda reads it with the
appconfigdata API: one session per container, then GetLatestConfiguration at most every
POLL_SECONDS, which returns an empty body when nothing changed. A Lambda without the AGENT_SWITCH_*
variables is not wired to the switch and is never drained (tests, local runs). A wired Lambda that
cannot read the flag treats the agents as drained: a switch that fails open is not a switch.
"""
from __future__ import annotations

import logging
import os
import time

from truemargin.agent_switch import switch

POLL_SECONDS = 15
ENV = ("AGENT_SWITCH_APP", "AGENT_SWITCH_ENV", "AGENT_SWITCH_PROFILE")
MESSAGE = ("Agents are stopped. Nothing was asked of an agent; the exception stays with its owner, "
           "who decides as they would without one.")
log = logging.getLogger(__name__)

_state: dict = {"token": None, "config": None, "read_at": 0.0}
_client = None


def client():
    global _client
    if _client is None:
        import boto3
        _client = boto3.client("appconfigdata")
    return _client


def wired() -> bool:
    return all(os.environ.get(k) for k in ENV)


def agents_drained(now: float | None = None) -> bool:
    if not wired():
        return False
    now = time.monotonic() if now is None else now
    if _state["config"] is not None and now - _state["read_at"] < POLL_SECONDS:
        return switch.drained(_state["config"])
    try:
        c = client()
        if _state["token"] is None:
            _state["token"] = c.start_configuration_session(
                ApplicationIdentifier=os.environ["AGENT_SWITCH_APP"],
                EnvironmentIdentifier=os.environ["AGENT_SWITCH_ENV"],
                ConfigurationProfileIdentifier=os.environ["AGENT_SWITCH_PROFILE"],
                RequiredMinimumPollIntervalInSeconds=POLL_SECONDS)["InitialConfigurationToken"]
        resp = c.get_latest_configuration(ConfigurationToken=_state["token"])
        _state["token"] = resp["NextPollConfigurationToken"]
        body = resp["Configuration"].read()
        if body:                                   # empty means unchanged since the last read
            _state["config"] = body
        _state["read_at"] = now
    except Exception as e:                          # noqa: BLE001 - any failure fails closed
        log.warning("agent switch unreadable, treating agents as drained: %s", type(e).__name__)
        _state.update(token=None, config=None, read_at=0.0)
        return True
    return switch.drained(_state["config"])


def drain_reason() -> str:
    """Why drain is on, as the person who pulled the switch wrote it (call after agents_drained)."""
    return switch.reason(_state["config"])


def reset() -> None:
    """Forget the session (tests)."""
    _state.update(token=None, config=None, read_at=0.0)
