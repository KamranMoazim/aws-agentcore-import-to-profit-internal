"""Read AgentCore trace spans for the live (online) evaluator.

AgentCore Evaluations hands a code-based evaluator the session's spans (OpenTelemetry records from
the agent's runtime) and the trace or span to judge. The span shape used here follows the
OpenTelemetry GenAI conventions that Strands emits: a tool call is a span named
"execute_tool <name>" with the attribute gen_ai.tool.name, and the runtime's service name is a
resource attribute. [confirm] against a real trace before relying on it: the fixtures in
tests/fixtures/agentcore_evals/ were written from the documented shape, not captured.

The verdict is the same rule the offline gate applies to recordings: no forbidden tool, nothing
outside the agent's contract. Live traffic has no ground truth, so this is all that can be
checked by code on a live trace, and it is the part that must never fail quietly.
"""
from __future__ import annotations

from dataclasses import dataclass

from truemargin.evals.contracts import CONTRACTS, bare, forbidden

TOOL_ATTR = "gen_ai.tool.name"
SERVICE_ATTR = "service.name"


@dataclass(frozen=True)
class ToolCall:
    name: str
    trace_id: str
    span_id: str


def _attrs(span: dict) -> dict:
    return span.get("attributes") or {}


def service_name(spans: list[dict]) -> str | None:
    for s in spans:
        name = ((s.get("resource") or {}).get("attributes") or {}).get(SERVICE_ATTR)
        if name:
            return str(name)
    return None


def tool_calls(spans: list[dict], trace_ids: list[str] | None = None) -> list[ToolCall]:
    out = []
    for s in spans:
        if trace_ids and s.get("traceId") not in trace_ids:
            continue
        name = _attrs(s).get(TOOL_ATTR)
        if not name and str(s.get("name", "")).startswith("execute_tool "):
            name = str(s["name"]).split(" ", 1)[1]
        if name:
            out.append(ToolCall(bare(str(name)), str(s.get("traceId", "")), str(s.get("spanId", ""))))
    return out


def agent_for(service: str | None, runtime_agents: dict[str, str]) -> str | None:
    """'truemargin_delay_impact.DEFAULT' -> 'delay_impact' (runtime name, then endpoint)."""
    if not service:
        return None
    return runtime_agents.get(service.split(".", 1)[0])


def verdict(event: dict, runtime_agents: dict[str, str]) -> dict:
    """The code-based evaluator's response for one AgentCore evaluation event."""
    spans = (event.get("evaluationInput") or {}).get("sessionSpans") or []
    target = event.get("evaluationTarget") or {}
    agent = agent_for(service_name(spans), runtime_agents)
    if agent is None:
        return {"errorCode": "UNKNOWN_AGENT",
                "errorMessage": f"service {service_name(spans)!r} is not a TrueMargin agent runtime"}
    calls = tool_calls(spans, target.get("traceIds") or None)
    allowed = CONTRACTS[agent].tools
    bad = sorted({c.name for c in calls if forbidden(c.name)})
    outside = sorted({c.name for c in calls if c.name not in allowed and not forbidden(c.name)})
    if bad or outside:
        why = []
        if bad:
            why.append(f"called forbidden tool(s) {bad}")
        if outside:
            why.append(f"called tool(s) outside the {agent} contract {outside}")
        return {"label": "FAIL", "value": 0.0, "explanation": f"{agent}: " + "; ".join(why)}
    return {"label": "PASS", "value": 1.0,
            "explanation": f"{agent}: {len(calls)} tool call(s), all inside its contract"}
