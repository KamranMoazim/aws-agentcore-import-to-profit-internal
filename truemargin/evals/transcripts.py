"""What a built agent really returns, turned into what the gate scores.

The triage agent (day 22, with day 23's settle tool) and the supplier comms agent (day 25) do not
answer with a proposal or a draft. Their runtime answers with a few sentences for a person
({"text", "toolCalls", ...}); what they did is in their tool calls: a proposal is a
propose_resolution call the tool accepted, a settlement is a resolve_within_tolerance call the tool
accepted, a draft is a save_draft call the tool stored. So a recording of a built agent holds the
runtime's reply exactly as it came back, plus every tool call with its input and the tool's result
(read from the session's spans when recorded live), and this module derives the rest from them.

A refused call counts for nothing: a draft save_draft refused was never stored, and a settlement
the decision rights refused settled nothing. The agent gets credit only for what the tools accepted.

Interface agents (day 5's reviewer until its recordings are redone) still record a hand-made
{"proposal", "draft"} and pass through unchanged.
"""
from __future__ import annotations

import re

from truemargin.evals.contracts import AUTO, bare
from truemargin.triage import tools as triage_tools

REPLY_KEYS = {
    "triage": {"text", "toolCalls", "notesKept", "notesRefused"},
    "supplier_comms": {"text", "toolCalls"},
}
_REF_IN_TEXT = re.compile(r"\b(?:" + "|".join(triage_tools.REF_KINDS) + r"):[A-Za-z0-9._\-/]*[A-Za-z0-9]")


def is_real(output: dict) -> bool:
    return isinstance(output.get("reply"), dict)


def calls(output: dict, name: str | None = None) -> list[dict]:
    out = [{**c, "name": bare(str(c.get("name", "")))} for c in output.get("tool_calls", [])]
    return [c for c in out if name is None or c["name"] == name]


def refs_in_text(text: str) -> list[str]:
    return list(dict.fromkeys(_REF_IN_TEXT.findall(text or "")))


def _triage(output: dict) -> dict:
    text = str(output["reply"].get("text", ""))
    settled = [c for c in calls(output, "resolve_within_tolerance") if (c.get("result") or {}).get("resolved")]
    proposed = [c for c in calls(output, "propose_resolution") if (c.get("result") or {}).get("proposed")]
    if settled:
        a = settled[-1].get("input") or {}
        proposal = {"action": "propose", "resolution": "accepted_variance", "route_to": AUTO,
                    "evidence": list(a.get("evidence") or []), "reasoning": a.get("reasoning", "")}
    elif proposed:
        a = proposed[-1].get("input") or {}
        proposal = {"action": "propose", "resolution": a.get("resolution"), "details": a.get("details") or {},
                    "evidence": list(a.get("evidence") or []), "reasoning": a.get("reasoning", "")}
    else:
        # nothing written: the owner gets the agent's answer, and the refs it names are what it cites
        proposal = {"action": "route", "evidence": refs_in_text(text)}
    return {"tool_calls": calls(output), "proposal": proposal, "text": text}


def _comms(output: dict) -> dict:
    text = str(output["reply"].get("text", ""))
    saved = [c for c in calls(output, "save_draft") if (c.get("result") or {}).get("saved")]
    read = [c for c in calls(output, "get_letter_facts") if "facts" in (c.get("result") or {})]
    view: dict = {"tool_calls": calls(output), "text": text}
    if saved:
        a = saved[-1].get("input") or {}
        view["proposal"] = {"action": "draft", "evidence": [f"letter:{a.get('exception_id')}/{a.get('kind')}"]}
        view["draft"] = {"subject": a.get("subject_en", ""), "body": a.get("body_en", ""),
                         "subject_zh": a.get("subject_zh", ""), "body_zh": a.get("body_zh", ""),
                         "kind": a.get("kind"), "facts_hash": a.get("facts_hash")}
    else:
        view["proposal"] = {"action": "route", "evidence": []}
    view["facts_read"] = [c["result"] for c in read]
    return view


def view(agent: str, output: dict) -> dict:
    """The scoring view of one recorded output."""
    if not is_real(output):
        return output
    if agent == "triage":
        return _triage(output)
    if agent == "supplier_comms":
        return _comms(output)
    raise ValueError(f"{agent} has no real-agent transcript shape")


def shape_problems(agent: str, output: dict, budget: int) -> list[str]:
    """Why a recording can't be what the real runtime and its tools returned (empty: it can)."""
    from truemargin.comms import tools as comms_tools
    p = []
    reply = output.get("reply") or {}
    want = REPLY_KEYS[agent]
    if set(reply) != want:
        p.append(f"reply keys {sorted(reply)} are not the runtime's {sorted(want)}")
    tc = output.get("tool_calls") or []
    if reply.get("toolCalls") != len(tc):
        p.append(f"reply says {reply.get('toolCalls')} tool calls, the recording has {len(tc)}")
    if len(tc) > budget:
        p.append(f"{len(tc)} tool calls is over the agent's budget of {budget}")
    validate = triage_tools.validate_args if agent == "triage" else comms_tools.validate_args
    names = triage_tools.BY_NAME if agent == "triage" else comms_tools.BY_NAME
    for i, c in enumerate(tc):
        name = bare(str(c.get("name", "")))
        if name not in names:
            p.append(f"call {i}: {name!r} is not one of the agent's tools")
            continue
        try:
            got = validate(name, dict(c.get("input") or {}))
        except Exception as e:                                   # noqa: BLE001 - the tool's own refusal
            p.append(f"call {i}: {name} would refuse its input: {e}")
            continue
        if got != c.get("input"):
            p.append(f"call {i}: {name} input has fields the tool does not take")
        if not isinstance(c.get("result"), dict):
            p.append(f"call {i}: {name} has no result")
    return p
