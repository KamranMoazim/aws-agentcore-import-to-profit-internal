"""AgentCore Evaluations' Evaluate operation against recorded responses (written from the
documented shape, not captured live: see tests/fixtures/agentcore_evals/README.md).

botocore's Stubber checks every request against the real bedrock-agentcore service model, so a
wrong field name or shape fails here even though no call leaves the machine."""
from __future__ import annotations

import json
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

from integrations.agentcore_evals import EvaluationsClient

FX = Path(__file__).resolve().parents[1] / "fixtures" / "agentcore_evals"
SPANS = json.loads((FX / "session_spans.triage.json").read_text())
TRACE = SPANS[0]["traceId"]


def fx(name: str) -> dict:
    return json.loads((FX / f"{name}.json").read_text())


@pytest.fixture
def stubbed():
    raw = boto3.client("bedrock-agentcore", region_name="us-east-1",
                       aws_access_key_id="testing", aws_secret_access_key="testing")
    with Stubber(raw) as stub:
        yield EvaluationsClient(raw), stub
        stub.assert_no_pending_responses()


def test_a_trace_scored_by_a_built_in_evaluator(stubbed):
    c, stub = stubbed
    stub.add_response("evaluate", fx("evaluate.helpfulness"), {
        "evaluatorId": "Builtin.Helpfulness", "evaluationInput": {"sessionSpans": SPANS},
        "evaluationTarget": {"traceIds": [TRACE]}})
    [r] = c.evaluate("Builtin.Helpfulness", SPANS, trace_ids=[TRACE])
    assert r.ok and r.value == 0.83 and r.label == "Very Helpful" and r.trace_id == TRACE and r.total_tokens == 1936


def test_ground_truth_goes_in_reference_inputs_with_its_session(stubbed):
    c, stub = stubbed
    stub.add_response("evaluate", fx("evaluate.helpfulness"), {
        "evaluatorId": "truemargin_assertions-a1B2c3D4e5", "evaluationInput": {"sessionSpans": SPANS},
        "evaluationReferenceInputs": [{
            "context": {"spanContext": {"sessionId": "sess-shp1042-0001"}},
            "assertions": [{"text": "The agent routes the bank change to the controller"}],
            "expectedTrajectory": {"toolNames": ["get_exception", "get_documents"]}}]})
    c.evaluate("truemargin_assertions-a1B2c3D4e5", SPANS, session_id="sess-shp1042-0001",
               assertions=["The agent routes the bank change to the controller"],
               expected_tools=["get_exception", "get_documents"])


def test_a_per_span_error_is_kept_and_left_out_of_the_mean(stubbed):
    c, stub = stubbed
    stub.add_response("evaluate", fx("evaluate.tool_selection.partial_error"), {
        "evaluatorId": "Builtin.ToolSelectionAccuracy", "evaluationInput": {"sessionSpans": SPANS},
        "evaluationTarget": {"spanIds": ["a1b2c3d4e5f60003", "a1b2c3d4e5f60004"]}})
    stub.add_response("evaluate", fx("evaluate.tool_selection.partial_error"), {
        "evaluatorId": "Builtin.ToolSelectionAccuracy", "evaluationInput": {"sessionSpans": SPANS},
        "evaluationTarget": {"spanIds": ["a1b2c3d4e5f60003", "a1b2c3d4e5f60004"]}})
    rs = c.evaluate("Builtin.ToolSelectionAccuracy", SPANS, span_ids=["a1b2c3d4e5f60003", "a1b2c3d4e5f60004"])
    assert [r.ok for r in rs] == [True, False] and rs[1].error.startswith("INSUFFICIENT_CONTEXT")
    assert c.scores(["Builtin.ToolSelectionAccuracy"], SPANS,
                    span_ids=["a1b2c3d4e5f60003", "a1b2c3d4e5f60004"]) == {"Builtin.ToolSelectionAccuracy": 1.0}


def test_a_service_error_surfaces(stubbed):
    c, stub = stubbed
    stub.add_client_error("evaluate", service_error_code="ValidationException", http_status_code=400)
    with pytest.raises(Exception, match="ValidationException"):
        c.evaluate("Builtin.Helpfulness", SPANS)


def test_bad_arguments_never_reach_the_service(stubbed):
    c, _ = stubbed
    with pytest.raises(ValueError, match="not both"):
        c.evaluate("Builtin.Helpfulness", SPANS, trace_ids=[TRACE], span_ids=["x"])
    with pytest.raises(ValueError, match="session id"):
        c.evaluate("Builtin.Helpfulness", SPANS, expected_response="Routed to the controller")
