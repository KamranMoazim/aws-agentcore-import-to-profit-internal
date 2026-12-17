"""The span attributes that tie an agent's work to a shipment and an exception, and how a trace
from CloudWatch (`aws/spans`, filled by Transaction Search) is read back.

Names used here, and where they come from:

    session.id                          AgentCore Runtime sets it on its spans (ADOT); we also
                                        send the X-Amzn-Bedrock-AgentCore-Runtime-Session-Id header
    gen_ai.operation.name               OpenTelemetry GenAI conventions, as Strands emits them:
    gen_ai.request.model                invoke_agent, chat, execute_tool
    gen_ai.usage.input_tokens
    gen_ai.usage.output_tokens
    gen_ai.tool.name
    service.name (resource)             '<runtime name>.<endpoint>', e.g. truemargin_triage.DEFAULT
    truemargin.shipment_ref             ours: set by each agent through Strands' trace_attributes,
    truemargin.exception_id             on its invoke_agent span
    truemargin.agent

Strands puts trace_attributes on the agent's own span only, so the tags are found per trace and
apply to every span in it (each model call and tool call of that invocation). [confirm] the
attribute names against a real trace in aws/spans before trusting a dashboard built on them:
the fixtures were written from the AgentCore and Strands documentation, not captured.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

SHIPMENT_ATTR = "truemargin.shipment_ref"
EXCEPTION_ATTR = "truemargin.exception_id"
AGENT_ATTR = "truemargin.agent"
SESSION_ATTR = "session.id"
OPERATION_ATTR = "gen_ai.operation.name"
MODEL_ATTR = "gen_ai.request.model"
INPUT_TOKENS_ATTR = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS_ATTR = "gen_ai.usage.output_tokens"
TOOL_ATTR = "gen_ai.tool.name"
SERVICE_ATTR = "service.name"

SPANS_LOG_GROUP = "aws/spans"          # Transaction Search's shared destination (no leading slash)


def trace_attributes(agent: str, *, shipment_ref: str | None = None,
                     exception_id: int | str | None = None) -> dict[str, str]:
    """What an agent passes to Strands' Agent(trace_attributes=...). Only non-empty values: an
    empty tag would put the span under a shipment called ''."""
    out = {AGENT_ATTR: agent}
    if shipment_ref:
        out[SHIPMENT_ATTR] = str(shipment_ref)
    if exception_id not in (None, ""):
        out[EXCEPTION_ATTR] = str(exception_id)
    return out


def attrs(span: Mapping) -> Mapping:
    return span.get("attributes") or {}


def service(span: Mapping) -> str | None:
    return ((span.get("resource") or {}).get("attributes") or {}).get(SERVICE_ATTR)


@dataclass(frozen=True)
class TraceTags:
    trace_id: str
    shipment_ref: str | None
    exception_id: str | None
    agent: str | None
    session_id: str | None
    service: str | None


def tags_by_trace(spans: Iterable[Mapping]) -> dict[str, TraceTags]:
    """One set of tags per trace: the first span in it that carries each tag."""
    found: dict[str, dict] = {}
    for s in spans:
        t = found.setdefault(str(s.get("traceId", "")), {})
        a = attrs(s)
        for key, attr in (("shipment_ref", SHIPMENT_ATTR), ("exception_id", EXCEPTION_ATTR),
                          ("agent", AGENT_ATTR), ("session_id", SESSION_ATTR)):
            if a.get(attr) not in (None, "") and key not in t:
                t[key] = str(a[attr])
        if "service" not in t and service(s):
            t["service"] = service(s)
    return {tid: TraceTags(tid, t.get("shipment_ref"), t.get("exception_id"), t.get("agent"),
                           t.get("session_id"), t.get("service")) for tid, t in found.items()}
