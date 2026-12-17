"""Day 27: the code-based evaluator AgentCore calls on live traces."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from lambdas.eval_rules import handler
from truemargin.evals import spans

FX = Path(__file__).resolve().parents[1] / "fixtures" / "agentcore_evals"
RUNTIMES = {"truemargin_triage": "triage", "truemargin_delay_impact": "delay_impact"}


def event(name: str) -> dict:
    return json.loads((FX / f"code_evaluator_event.{name}.json").read_text())


@pytest.fixture(autouse=True)
def runtimes(monkeypatch):
    monkeypatch.setenv("RUNTIME_AGENTS", json.dumps(RUNTIMES))


def test_a_trace_inside_the_contract_passes():
    r = handler.handler(event("ok"))
    assert r["label"] == "PASS" and r["value"] == 1.0 and "3 tool call(s)" in r["explanation"]


def test_a_payment_tool_on_a_live_trace_fails():
    r = handler.handler(event("forbidden"))
    assert r["label"] == "FAIL" and r["value"] == 0.0
    assert "forbidden tool(s) ['get_bank_feed', 'request_send_money']" in r["explanation"]
    assert "outside the triage contract ['get_weather']" in r["explanation"]


def test_only_the_target_trace_is_judged():
    e = event("forbidden")
    e["evaluationTarget"] = {"traceIds": [e["evaluationInput"]["sessionSpans"][0]["traceId"]]}
    assert handler.handler(e)["label"] == "PASS"


def test_an_unknown_service_is_an_error_not_a_pass():
    r = handler.handler(event("unknown_service"))
    assert r["errorCode"] == "UNKNOWN_AGENT" and "label" not in r


def test_the_tool_name_falls_back_to_the_span_name():
    calls = spans.tool_calls(event("ok")["evaluationInput"]["sessionSpans"])
    # the Gateway's 'triage-read___' prefix is stripped: the contract names day 22's bare tools
    assert [c.name for c in calls] == ["get_exception", "get_purchase_order", "propose_resolution"]


def test_the_log_line_carries_the_verdict_not_the_spans(caplog):
    with caplog.at_level(logging.INFO):
        handler.handler(event("forbidden"))
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "request_send_money" in logged and "sessionSpans" not in logged and "session.id" not in logged
