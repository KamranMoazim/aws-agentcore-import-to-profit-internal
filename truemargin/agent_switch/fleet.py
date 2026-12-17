"""Day 29: every agent Gateway, its tools, and the Cedar that stops all of them at once.

Three agents call tools through a Gateway: triage (day 22), supplier comms (day 25) and the
document reviewer (day 5). The delay-impact agent (day 7) has no tools: it is handed facts and
returns text, so there is nothing for a policy to deny, and drain mode is what stops it.

`policy_set(gateway, arn, stop)` is what that Gateway's policy engine holds: its base policies
(day 23's decision rights for triage, policies/agent_tools.cedar for the other two) and, while the
stop is on, policies/stop.cedar. `schema()` is the Cedar schema AgentCore would generate for all
three, built the way day 23 builds it, with IamEntity added for the reviewer's IAM-checked Gateway.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from truemargin.comms import tools as comms_tools
from truemargin.triage import cedar, tools as triage_tools
from truemargin.triage.tools import Tool

POLICIES = Path(__file__).resolve().parents[2] / "policies"
STOP_FILE = POLICIES / "stop.cedar"
BASE_FILE = POLICIES / "agent_tools.cedar"
STOP_ID = "stop_all_agent_tools"

# Day 5's reviewer tools, as truemargin_stack.reviewer.TOOLS declares them (a test keeps the two equal).
REVIEWER_TARGET = "reviewer-tools"
_DOC = {"documentId": {"type": "integer", "description": "TrueMargin document id, as in the exception"}}
REVIEWER_TOOLS: tuple[Tool, ...] = (
    Tool("get_document", "Read one stored document.", _DOC, ("documentId",), REVIEWER_TARGET),
    Tool("get_fields", "Read every field extracted from the document.", _DOC, ("documentId",), REVIEWER_TARGET),
    Tool("get_po", "Read a purchase order.", {"poNumber": {"type": "string", "description": "Like PO-1042"}},
         ("poNumber",), REVIEWER_TARGET),
)


@dataclass(frozen=True)
class Gateway:
    key: str                     # the agent, as config/models.json names it
    name: str                    # the Gateway's name; its ARN ends gateway/<name>-<suffix>
    principal: str               # the Cedar principal type its authorizer produces
    tools: tuple[Tool, ...]
    base: tuple[str, ...]        # policy ids it holds when the stop is off
    day: int


GATEWAYS: dict[str, Gateway] = {g.key: g for g in (
    Gateway("triage", "truemargin-triage", "OAuthUser", triage_tools.TOOLS,
            tuple(pid for pid, _ in cedar.statements()), 22),
    Gateway("supplier_comms", "truemargin-supplier-comms", "OAuthUser", comms_tools.TOOLS,
            ("supplier_comms_tools",), 25),
    Gateway("document_reviewer", "truemargin-reviewer", "IamEntity", REVIEWER_TOOLS, ("reviewer_tools",), 5),
)}
# Agents with no Gateway: drain mode is their only stop.
TOOLLESS_AGENTS = ("delay_impact",)


def stop_statement() -> str:
    [(pid, body)] = cedar.statements(STOP_FILE.read_text())
    if pid != STOP_ID:
        raise ValueError(f"policies/stop.cedar must hold {STOP_ID}, not {pid}")
    return body


def base_statements(gateway: str) -> list[tuple[str, str]]:
    g = GATEWAYS[gateway]
    if gateway == "triage":
        return cedar.statements()
    found = dict(cedar.statements(BASE_FILE.read_text()))
    return [(pid, found[pid]) for pid in g.base]


def stop_policy_name(gateway: str) -> str:
    """The name the stop takes in that Gateway's policy engine; restarting deletes exactly this one."""
    return f"stop_{gateway}"


def policy_set(gateway: str, gateway_arn: str, stop: bool) -> list[tuple[str, str]]:
    """[(policy name, Cedar text)] that Gateway's engine holds, in order, the stop last."""
    out = [(pid, cedar.render(body, gateway_arn)) for pid, body in base_statements(gateway)]
    if stop:
        out.append((stop_policy_name(gateway), cedar.render(stop_statement(), gateway_arn)))
    return out


def as_text(policies: list[tuple[str, str]]) -> str:
    return "\n".join(f'@id("{pid}")\n{text}' for pid, text in policies)


def schema() -> dict:
    """Day 23's generated schema, for every agent tool, each action naming its Gateway's principal type."""
    out = cedar.agentcore_schema(tuple(t for g in GATEWAYS.values() for t in g.tools))
    ns = out["AgentCore"]
    ns["entityTypes"]["IamEntity"] = {"shape": {"type": "Record", "attributes": {"id": {"type": "String"}}}}
    for g in GATEWAYS.values():
        for t in g.tools:
            ns["actions"][cedar.action(t)]["appliesTo"]["principalTypes"] = [g.principal]
    return out


def actions(gateway: str) -> list[str]:
    return [cedar.action(t) for t in GATEWAYS[gateway].tools]
