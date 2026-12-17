"""A scripted stand-in for Bedrock Converse, so the agent's loop is tested with no model and no AWS.

Each step is either a ready response or a function of the conversation so far. Every call is
recorded, so a test can check exactly what the model was shown.
"""
from __future__ import annotations

import copy
import itertools

_ids = itertools.count(1)


def text(t: str, stop: str = "end_turn") -> dict:
    return {"output": {"message": {"role": "assistant", "content": [{"text": t}]}}, "stopReason": stop}


def tool_use(*calls: tuple[str, dict]) -> dict:
    return {"output": {"message": {"role": "assistant", "content": [
        {"toolUse": {"toolUseId": f"t{next(_ids)}", "name": name, "input": args}} for name, args in calls]}},
        "stopReason": "tool_use"}


class ScriptedModel:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls: list[dict] = []

    def converse(self, *, system, messages, tools):
        self.calls.append({"system": system, "messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)})
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        return step(messages) if callable(step) else step


def tool_results(messages: list[dict]) -> list[dict]:
    """Every toolResult the model has been shown, in order."""
    return [c["toolResult"] for m in messages if m["role"] == "user" for c in m["content"] if "toolResult" in c]
