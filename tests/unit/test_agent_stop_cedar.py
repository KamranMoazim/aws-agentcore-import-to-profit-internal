"""Day 29: policies/stop.cedar against day 23's matrix and the other two Gateways, offline with cedarpy.

With the stop on, every tool of every agent Gateway is denied for every principal those Gateways
admit, however small the variance or however harmless the read. With it off, day 23's decisions are
exactly what they were, and the comms and reviewer Gateways allow exactly the tools they expose."""
from functools import lru_cache
from itertools import product

import cedarpy
import pytest

from tests.unit import test_decision_rights_cedar as day23
from truemargin.agent_switch import fleet
from truemargin.triage import cedar, decision_rights as dr, tools

ARNS = {"triage": day23.GATEWAY,
        "supplier_comms": "arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/truemargin-supplier-comms-a1b2c3d4e5",
        "document_reviewer": "arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/truemargin-reviewer-f6e5d4c3b2"}
PRINCIPALS = {
    "OAuthUser": ["s-ana", "s-mei", "s-sam-controller"],           # a clerk, a buyer, the controller
    "IamEntity": ["arn:aws:iam::111122223333:role/truemargin-reviewer-runtime"],
}


def engine_text(stop: set[str] = frozenset(), gateways=tuple(fleet.GATEWAYS)) -> str:
    """One engine holding every Gateway's policies, as -c agent_switch_gateways=all deploys it."""
    return fleet.as_text([p for g in gateways for p in fleet.policy_set(g, ARNS[g], g in stop)])


@lru_cache(maxsize=None)
def _text(stop: frozenset) -> str:
    return engine_text(stop)


def decide(gateway: str, tool: str, inp: dict, principal: str, stop: frozenset = frozenset(),
           gateway_arn: str | None = None) -> str:
    g = fleet.GATEWAYS[gateway]
    arn = gateway_arn or ARNS[gateway]
    entities = [{"uid": {"type": f"AgentCore::{g.principal}", "id": principal}, "attrs": {"id": principal},
                 "parents": []},
                {"uid": {"type": "AgentCore::Gateway", "id": arn}, "attrs": {}, "parents": []}]
    t = next(t for t in g.tools if t.name == tool)
    req = {"principal": f'AgentCore::{g.principal}::"{principal}"', "action": f'AgentCore::Action::"{cedar.action(t)}"',
           "resource": f'AgentCore::Gateway::"{arn}"', "context": {"input": inp}}
    r = cedarpy.is_authorized(req, _text(frozenset(stop)), entities, schema=fleet.schema())
    assert not r.diagnostics.errors, r.diagnostics.errors
    return r.decision.value


# ---- day 23's matrix, as calls ----------------------------------------------------------------------

KINDS = sorted(set(dr.LIMITS) | set(dr.NEVER_ALONE) | {"unclassified"})
BPS = (-50, 0, 49, 100, 199, 200, 499, 500, 730, 10_000)
USD = (0, 4_800, 11_000, 29_999, 30_000, 99_999, 100_000, 500_000)


def triage_calls() -> list[tuple[str, dict]]:
    calls = []
    for t in tools.TOOLS:
        if t.target == tools.READ_TARGET:
            calls.append((t.name, {"exception_id": 2} if "exception_id" in t.properties
                          else {next(iter(t.properties)): "PO-1042"}))
    calls.append(("propose_resolution", {"exception_id": 2, "resolution": "debit_note", "reasoning": "short",
                                         "evidence": ["match:2"]}))
    for kind, bp, usd in product(KINDS, BPS, USD):
        calls.append(("resolve_within_tolerance", {"exception_id": 2, "exception_type": kind, "variance_bp": bp,
                                                   "amount_usd_minor": usd, "reasoning": "inside the limits",
                                                   "evidence": ["variance:1"]}))
    return calls


def other_calls(gateway: str) -> list[tuple[str, dict]]:
    out = []
    for t in fleet.GATEWAYS[gateway].tools:
        inp = {k: (2 if p["type"] == "integer" else "debit_note" if k == "kind" else "x")
               for k, p in t.properties.items()}
        out.append((t.name, inp))
    return out


def all_calls():
    for gateway in fleet.GATEWAYS:
        calls = triage_calls() if gateway == "triage" else other_calls(gateway)
        for principal in PRINCIPALS[fleet.GATEWAYS[gateway].principal]:
            for tool, inp in calls:
                yield gateway, principal, tool, inp


def test_the_stop_is_one_statement_and_every_gateways_policies_validate_with_and_without_it():
    assert [pid for pid, _ in cedar.statements(fleet.STOP_FILE.read_text())] == [fleet.STOP_ID]
    for stop in (frozenset(), frozenset(fleet.GATEWAYS)):
        result = cedarpy.validate_policies(_text(stop), fleet.schema())
        assert result.validation_passed, [str(e) for e in result.errors]


def test_with_the_stop_off_day_23s_matrix_is_unchanged():
    allowed = 0
    for tool, inp in triage_calls():
        theirs = day23.decide(cedar.action(tools.BY_NAME[tool]), inp)[0]
        ours = decide("triage", tool, inp, "s-ana")
        assert ours == theirs, (tool, inp)
        allowed += ours == "Allow"
    assert allowed > 50                     # the matrix has real Allows for the stop to take away


def test_with_the_stop_off_comms_and_the_reviewer_keep_exactly_their_own_tools():
    for gateway in ("supplier_comms", "document_reviewer"):
        for principal in PRINCIPALS[fleet.GATEWAYS[gateway].principal]:
            for tool, inp in other_calls(gateway):
                assert decide(gateway, tool, inp, principal) == "Allow", (gateway, tool)
                # the permit names its own Gateway: the same tool through any other Gateway is denied
                assert decide(gateway, tool, inp, principal, gateway_arn=ARNS["triage"]) == "Deny"


def test_with_the_stop_on_every_agent_tool_call_for_every_agent_principal_is_denied():
    every = frozenset(fleet.GATEWAYS)
    n = 0
    for gateway, principal, tool, inp in all_calls():
        assert decide(gateway, tool, inp, principal, stop=every) == "Deny", (gateway, principal, tool, inp)
        n += 1
    assert n > 1500
    assert {t.name for g in fleet.GATEWAYS.values() for t in g.tools} == \
        {tool for _, _, tool, _ in all_calls()}


@pytest.mark.parametrize("stopped", list(fleet.GATEWAYS))
def test_a_stop_on_one_gateway_leaves_the_others_as_they_were(stopped):
    for gateway, principal, tool, inp in all_calls():
        if gateway == "triage" and tool == "resolve_within_tolerance" and inp["variance_bp"] not in (0, 730):
            continue                        # a slice of the matrix is enough here; the full one runs above
        before = decide(gateway, tool, inp, principal)
        after = decide(gateway, tool, inp, principal, stop=frozenset({stopped}))
        assert after == ("Deny" if gateway == stopped else before), (stopped, gateway, tool)


def test_policy_names_are_what_the_restart_deletes_and_nothing_else():
    for g in fleet.GATEWAYS:
        on = [n for n, _ in fleet.policy_set(g, ARNS[g], stop=True)]
        off = [n for n, _ in fleet.policy_set(g, ARNS[g], stop=False)]
        assert on == off + [fleet.stop_policy_name(g)]
        assert fleet.stop_policy_name(g) not in off
    assert len({fleet.stop_policy_name(g) for g in fleet.GATEWAYS}) == len(fleet.GATEWAYS)


def test_the_tool_list_is_the_fleets_whole_tool_list():
    from truemargin.comms import tools as comms_tools
    assert fleet.GATEWAYS["triage"].tools == tools.TOOLS
    assert fleet.GATEWAYS["supplier_comms"].tools == comms_tools.TOOLS
    assert [t.name for t in fleet.REVIEWER_TOOLS] == ["get_document", "get_fields", "get_po"]
    assert fleet.TOOLLESS_AGENTS == ("delay_impact",)
