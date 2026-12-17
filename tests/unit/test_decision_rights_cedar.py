"""Day 23: policies/decision_rights.cedar, checked offline with cedarpy against the schema AgentCore
would generate from the Gateway's tools, and against the Python mirror the tool code uses."""
from functools import lru_cache
from itertools import product

import cedarpy
import pytest

from truemargin.matching.tolerance import TOLERANCES
from truemargin.triage import cedar, decision_rights as dr, tools

GATEWAY = "arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/truemargin-triage-abcdef1234"
RESOLVE = cedar.action(tools.BY_NAME["resolve_within_tolerance"])


@lru_cache(maxsize=1)
def policies() -> str:
    return "\n".join(f'@id("{pid}")\n{cedar.render(s, GATEWAY)}' for pid, s in cedar.statements())


ENTITIES = [{"uid": {"type": "AgentCore::OAuthUser", "id": "s-ana"}, "attrs": {"id": "s-ana"}, "parents": []},
            {"uid": {"type": "AgentCore::Gateway", "id": GATEWAY}, "attrs": {}, "parents": []}]


def decide(action: str, inp: dict, extra: str = "", schema: dict | None = None) -> tuple[str, list[str]]:
    req = {"principal": 'AgentCore::OAuthUser::"s-ana"', "action": f'AgentCore::Action::"{action}"',
           "resource": f'AgentCore::Gateway::"{GATEWAY}"', "context": {"input": inp}}
    r = cedarpy.is_authorized(req, policies() + extra, ENTITIES, schema=schema or cedar.agentcore_schema())
    # cedarpy names policies policy0, policy1, ... in file order; map them back to the @id
    ids = [pid for pid, _ in cedar.statements()] + ["oops"]
    return r.decision.value, sorted(ids[int(x.removeprefix("policy"))] for x in r.diagnostics.reasons)


def resolve(kind: str, bp: int, usd: int) -> str:
    return decide(RESOLVE, {"exception_id": 2, "exception_type": kind, "variance_bp": bp, "amount_usd_minor": usd,
                            "reasoning": "inside the limits", "evidence": ["variance:1"]})[0]


def test_the_file_splits_into_one_statement_per_policy_and_validates():
    ids = [pid for pid, _ in cedar.statements()]
    assert ids == ["read_tools", "propose", "resolve_quantity_within_tolerance", "resolve_price_within_tolerance",
                   "resolve_freight_within_tolerance", "never_alone", "no_negative_variance", "only_triage_tools"]
    result = cedarpy.validate_policies(policies(), cedar.agentcore_schema())
    assert result.validation_passed, [str(e) for e in result.errors]


def test_splitting_refuses_a_block_with_two_statements_or_a_repeated_id():
    with pytest.raises(ValueError, match="exactly one"):
        cedar.statements('@id("a")\npermit (principal, action, resource);\npermit (principal, action, resource);')
    with pytest.raises(ValueError, match="unique"):
        cedar.statements('@id("a")\npermit (principal, action, resource);\n@id("a")\nforbid (principal, action, resource);')
    with pytest.raises(ValueError, match="no @id"):
        cedar.statements("permit (principal, action, resource);")


def test_reading_and_proposing_are_always_allowed():
    for t in tools.TOOLS:
        if t.target == tools.READ_TARGET:
            args = {"exception_id": 2} if "exception_id" in t.properties else {next(iter(t.properties)): "PO-1042"}
            assert decide(cedar.action(t), args)[0] == "Allow", t.name
    assert decide(cedar.action(tools.BY_NAME["propose_resolution"]),
                  {"exception_id": 2, "resolution": "debit_note", "reasoning": "short", "evidence": ["match:2"]}) == \
        ("Allow", ["propose"])


def test_the_running_examples_three_cases():
    # the lamps: 5 of 100 short, 110.00 USD. Day 12 raised it because it is outside tolerance.
    assert resolve("match.quantity_short", 500, 11000) == "Deny"
    # Bluewater's freight bill: 7.3% and 232.00 USD over the accrual. Under 300 USD but not under 5%.
    assert resolve("freight_vs_accrual", 730, 23200) == "Deny"
    # a freight bill 3% and 95.40 USD over: settled alone
    assert decide(RESOLVE, {"exception_id": 9, "exception_type": "freight_vs_accrual", "variance_bp": 300,
                            "amount_usd_minor": 9540, "reasoning": "x", "evidence": ["exception:9"]}) == \
        ("Allow", ["resolve_freight_within_tolerance"])
    # the duty difference, 258.40 USD: never alone, whatever the numbers
    assert resolve("duty_vs_estimate", 1, 1) == "Deny"


TYPES = list(dr.LIMITS) + list(dr.NEVER_ALONE) + ["receiving_damaged", "stock_difference"]
BPS = [-1, 0, 1, 99, 100, 101, 199, 200, 201, 499, 500, 501, 10_000]
USDS = [-1, 0, 1, 4999, 5000, 5001, 19_999, 20_000, 20_001, 29_999, 30_000, 30_001, 99_999_999]


def test_cedar_and_the_python_mirror_agree_on_every_case_of_the_grid():
    cases = list(product(TYPES, BPS, USDS))
    assert len(cases) > 1500
    disagree = [(t, b, u) for t, b, u in cases
                if (resolve(t, b, u) == "Allow") != dr.per_call(t, b, u).allowed]
    assert disagree == []


def test_the_policy_numbers_are_day_12s_tolerances_and_plan_md_s_table():
    text = cedar.POLICY_FILE.read_text()
    q, p = TOLERANCES.quantity, TOLERANCES.price
    assert f"variance_bp < {q.max_bp} &&\n    context.input.amount_usd_minor < {q.max_usd_minor}" in text
    assert f"variance_bp < {p.max_bp} &&\n    context.input.amount_usd_minor < {p.max_usd_minor}" in text
    assert (q.max_bp, q.max_usd_minor, p.max_bp, p.max_usd_minor) == (200, 20_000, 100, 5_000)
    assert (dr.LIMITS["freight_vs_accrual"].max_bp, dr.LIMITS["freight_vs_accrual"].max_usd_minor) == (500, 30_000)
    for pid in {lim.policy_id for lim in dr.LIMITS.values()}:
        assert f'@id("{pid}")' in text


def test_a_payment_tool_added_to_the_gateway_is_denied_even_with_a_permit():
    pay = tools.Tool("pay_supplier", "Pay a supplier", {"amount_minor": {"type": "integer"}}, ("amount_minor",),
                     "payments")
    schema = cedar.agentcore_schema(tools.TOOLS + (pay,))
    assert decide("payments___pay_supplier", {"amount_minor": 1}, schema=schema)[0] == "Deny"   # default deny
    oops = f'\n@id("oops")\npermit (principal, action == AgentCore::Action::"payments___pay_supplier", ' \
           f'resource == AgentCore::Gateway::"{GATEWAY}");'
    decision, reasons = decide("payments___pay_supplier", {"amount_minor": 1}, extra=oops, schema=schema)
    assert (decision, reasons) == ("Deny", ["only_triage_tools"])


def test_never_alone_wins_over_a_permit_added_by_mistake():
    oops = f'\n@id("oops")\npermit (principal, action, resource == AgentCore::Gateway::"{GATEWAY}");'
    assert decide(RESOLVE, {"exception_id": 1, "exception_type": "vendor_bank_change", "variance_bp": 0,
                            "amount_usd_minor": 0, "reasoning": "x", "evidence": ["x:1"]}, extra=oops) == \
        ("Deny", ["never_alone"])


def test_negative_numbers_pass_no_limit():
    assert resolve("match.price", -50, 100) == "Deny"
    assert resolve("match.price", 50, -100) == "Deny"
    assert resolve("match.price", 50, 100) == "Allow"


def test_another_gateway_gets_nothing():
    req = {"principal": 'AgentCore::OAuthUser::"s-ana"', "action": f'AgentCore::Action::"{RESOLVE}"',
           "resource": 'AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/other-x"',
           "context": {"input": {"exception_id": 1, "exception_type": "match.price", "variance_bp": 1,
                                 "amount_usd_minor": 1, "reasoning": "x", "evidence": ["x:1"]}}}
    ents = ENTITIES + [{"uid": {"type": "AgentCore::Gateway", "id": req["resource"].split('"')[1]},
                        "attrs": {}, "parents": []}]
    assert cedarpy.is_authorized(req, policies(), ents, schema=cedar.agentcore_schema()).decision.value == "Deny"
