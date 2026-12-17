"""Day 28: cost per shipment from recorded usage (tests/fixtures/ops/usage_shipments.json, written
by hand from the documented span and usage-log shape, not captured), and the span tags."""
import json
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import ROOT, load_json
from truemargin.ops import cost, telemetry

U = load_json("ops/usage_shipments.json")
MODELS = json.loads((ROOT / "config" / "models.json").read_text())
PRICES = cost.load_prices()
EXC_SHIP = {k: v["shipment_ref"] for k, v in U["exceptions"].items()}


def usage():
    rm = cost.agent_models(MODELS)
    return (cost.usage_from_spans(U["spans"], runtime_models=rm) + cost.usage_from_runtime_logs(U["runtime_usage"], U["spans"])
            + cost.usage_from_counts(U["counts"]))


def costs():
    return cost.cost_per_shipment(usage(), PRICES, EXC_SHIP)


def test_shp_1042_costs_88_cents_to_run_and_40_of_it_is_agents():
    c = costs()["SHP-1042"]
    assert c.micro == {"bda": 480_000, "data_api": 644, "gateway": 220, "model_input": 310_420, "model_output": 86_020,
                       "policy": 1_100, "runtime_cpu": 1_172, "runtime_memory": 1_635, "step_functions": 3_800}
    assert c.total_micro == 885_011 and c.usd == Decimal("0.8850")
    assert c.agent_micro == 400_567
    assert c.quantities["model_input"] == 141_100 and c.quantities["model_output"] == 7_820
    assert c.quantities["gateway"] == c.quantities["policy"] == 44


def test_planted_the_freight_exception_triaged_three_times_is_half_the_agent_bill():
    c = costs()["SHP-1042"]
    assert c.by_exception == {"101": 199_849, "102": 47_776, "103": 69_916, "104": 45_576, "105": 25_440}
    assert max(c.by_exception, key=c.by_exception.get) == "101"
    assert c.by_exception["101"] * 2 > c.agent_micro - 25_000           # ~half, the delay agent aside


def test_planted_a_console_test_run_lands_in_unattributed_not_nowhere():
    un = costs()[cost.UNATTRIBUTED]
    assert un.total_micro == 4_383 and un.by_exception == {}
    everything = sum(PRICES.micro(u.component, u.quantity, u.model_id) for u in usage())
    assert abs(sum(c.exact_micro for c in costs().values()) - everything) == 0


def test_shp_1041_for_comparison():
    c = costs()["SHP-1041"]
    assert c.usd == Decimal("0.4947") and c.by_exception == {"91": 44_586, "92": 46_346}


def test_tokens_are_counted_once_from_chat_spans_not_again_from_the_agent_span():
    trace = [s for s in U["spans"] if s["traceId"] == "e1050001" + "0" * 24]
    inp = sum(u.quantity for u in cost.usage_from_spans(trace) if u.component == "model_input")
    assert inp == 3600 + 4900
    agent_only = [s for s in trace if s["attributes"]["gen_ai.operation.name"] == "invoke_agent"]
    assert sum(u.quantity for u in cost.usage_from_spans(agent_only) if u.component == "model_input") == 8500


def test_a_span_without_a_model_is_priced_by_its_runtime_and_an_unknown_model_is_refused():
    span = {"traceId": "x", "spanId": "1", "name": "chat",
            "attributes": {"gen_ai.operation.name": "chat", "gen_ai.usage.input_tokens": 1000},
            "resource": {"attributes": {"service.name": "truemargin_triage.DEFAULT"}}}
    [u] = cost.usage_from_spans([span], runtime_models=cost.agent_models(MODELS))
    assert u.model_id == "us.anthropic.claude-sonnet-5" and PRICES.micro(u.component, u.quantity, u.model_id) == 2200
    with pytest.raises(cost.UnknownPrice):
        cost.cost_per_shipment(cost.usage_from_spans([span]), PRICES)


def test_without_policy_on_the_gateway_there_are_no_policy_decisions():
    u = cost.usage_from_spans(U["spans"], policy_enforced=False)
    assert not [x for x in u if x.component == "policy"] and [x for x in u if x.component == "gateway"]


def test_counts_are_checked():
    with pytest.raises(ValueError):
        cost.usage_from_counts([{"shipment_ref": "SHP-1", "component": "model_input", "quantity": 1}])
    with pytest.raises(ValueError):
        cost.usage_from_counts([{"shipment_ref": "SHP-1", "component": "bda", "quantity": -1}])


def test_every_pinned_model_has_a_price():
    pinned = {a["model_id"] for a in MODELS["agents"].values()} | {MODELS["judge"]["model_id"],
                                                                    MODELS["embeddings"]["model_id"]}
    assert pinned <= set(PRICES.models)


def test_prices_match_plans_cost_model():
    assert PRICES.models["us.anthropic.claude-sonnet-5"] == (Decimal("2.20"), Decimal("11.00"))
    assert PRICES.units["bda_page"] == Decimal("0.040")
    assert PRICES.units["sfn_transition"] * 1000 == Decimal("0.025")
    assert PRICES.units["gateway_call"] * 1000 == Decimal("0.005")
    assert PRICES.units["data_api_request"] * 1_000_000 == Decimal("0.35")
    assert cost.prices_from(json.loads(cost.compact_prices())) == PRICES
    assert len(cost.compact_prices()) < 1024


usage_st = st.builds(
    cost.Usage, st.sampled_from([c for c in cost.COMPONENTS if not c.startswith("model_")]),
    st.decimals(min_value=0, max_value=10**6, places=4, allow_nan=False, allow_infinity=False),
    st.sampled_from(["SHP-1042", "SHP-1041", None]), st.sampled_from([None, "101", "91", "999"]))


@given(st.lists(usage_st, max_size=40))
def test_rounding_and_attribution_keep_every_micro_dollar(us):
    out = cost.cost_per_shipment(us, PRICES, EXC_SHIP)
    exact = sum((PRICES.micro(u.component, u.quantity) for u in us), Decimal(0))
    assert sum(c.exact_micro for c in out.values()) == exact
    for c in out.values():
        assert c.total_micro == sum(c.micro.values())
        assert abs(c.total_micro - c.exact_micro) <= Decimal(len(c.micro)) / 2


@given(st.lists(usage_st, min_size=1, max_size=20), st.randoms())
def test_the_order_usage_arrives_in_does_not_change_the_bill(us, rnd):
    shuffled = list(us)
    rnd.shuffle(shuffled)
    a, b = cost.cost_per_shipment(us, PRICES, EXC_SHIP), cost.cost_per_shipment(shuffled, PRICES, EXC_SHIP)
    assert {k: v.micro for k, v in a.items()} == {k: v.micro for k, v in b.items()}


# ---------------------------------------------------------------- span tags

def test_trace_attributes_drop_empty_values():
    assert telemetry.trace_attributes("triage", exception_id=101) == {
        "truemargin.agent": "triage", "truemargin.exception_id": "101"}
    assert telemetry.trace_attributes("delay_impact", shipment_ref="SHP-1042", exception_id="") == {
        "truemargin.agent": "delay_impact", "truemargin.shipment_ref": "SHP-1042"}


def test_tags_are_found_per_trace_and_runtime_usage_follows_the_session():
    tags = telemetry.tags_by_trace(U["spans"])
    t = tags["e1010001" + "0" * 24]
    assert (t.exception_id, t.agent, t.service) == ("101", "triage", "truemargin_triage.DEFAULT")
    assert t.session_id.startswith("triage-101-")
    assert tags["c0ffee00000000000000000000000001"].exception_id is None
    ru = cost.usage_from_runtime_logs(U["runtime_usage"], U["spans"])
    assert {u.exception_id for u in ru if u.source.startswith("usage:triage-101-")} == {"101"}


def test_the_agents_tag_their_spans_with_these_names():
    """The agent images carry no truemargin/ops code, so the names are written out in main.py;
    this keeps them the same as the names the cost code reads."""
    triage = (ROOT / "agents/triage/main.py").read_text()
    delay = (ROOT / "agents/delay_impact/main.py").read_text()
    for src, keys in ((triage, (telemetry.AGENT_ATTR, telemetry.EXCEPTION_ATTR)),
                      (delay, (telemetry.AGENT_ATTR, telemetry.SHIPMENT_ATTR))):
        assert "trace_attributes=" in src
        for k in keys:
            assert f'"{k}"' in src
    for name in ("triage", "delay_impact"):
        assert "aws-opentelemetry-distro" in (ROOT / f"agents/{name}/requirements.txt").read_text()
        assert 'CMD ["opentelemetry-instrument", "python", "main.py"]' in (ROOT / f"agents/{name}/Dockerfile").read_text()
