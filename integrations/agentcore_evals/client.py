"""AgentCore Evaluations, on-demand: score one session's spans with a built-in or custom evaluator.

Wraps the data-plane Evaluate operation (boto3 "bedrock-agentcore", evaluate: POST
/evaluations/evaluate/{evaluatorId}). Request: evaluatorId, evaluationInput.sessionSpans, an
optional evaluationTarget (traceIds or spanIds) and optional evaluationReferenceInputs (ground
truth: expectedResponse, assertions, expectedTrajectory). Response: evaluationResults, one per
target, each with value, label, explanation, tokenUsage, or errorCode and errorMessage.

The release gate does not call this: it scores recordings with code. scripts/live_evals.py uses it
to put built-in judge scores (Builtin.Helpfulness and the like) next to each new recording, as
advice for the person reviewing a model change. The contract tests run it against recorded
responses written from the documented shape (tests/fixtures/agentcore_evals/), not captured live.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EvaluationResult:
    evaluator_id: str
    label: str | None
    value: float | None
    explanation: str
    trace_id: str | None
    error: str | None = None
    total_tokens: int = 0

    @property
    def ok(self) -> bool:
        return self.error is None


class EvaluationsClient:
    def __init__(self, client=None, region: str | None = None):
        if client is None:
            import boto3
            client = boto3.client("bedrock-agentcore", region_name=region)
        self._c = client

    def evaluate(self, evaluator_id: str, session_spans: list[dict], *, trace_ids: list[str] | None = None,
                 span_ids: list[str] | None = None, session_id: str | None = None,
                 expected_response: str | None = None, assertions: list[str] | None = None,
                 expected_tools: list[str] | None = None) -> list[EvaluationResult]:
        if trace_ids and span_ids:
            raise ValueError("give trace_ids or span_ids, not both")
        req: dict = {"evaluatorId": evaluator_id, "evaluationInput": {"sessionSpans": session_spans}}
        if trace_ids:
            req["evaluationTarget"] = {"traceIds": list(trace_ids)}
        elif span_ids:
            req["evaluationTarget"] = {"spanIds": list(span_ids)}
        if expected_response or assertions or expected_tools:
            if not session_id:
                raise ValueError("ground truth needs the session id it belongs to")
            ref: dict = {"context": {"spanContext": {"sessionId": session_id}}}
            if expected_response:
                ref["expectedResponse"] = {"text": expected_response}
            if assertions:
                ref["assertions"] = [{"text": a} for a in assertions]
            if expected_tools:
                ref["expectedTrajectory"] = {"toolNames": list(expected_tools)}
            req["evaluationReferenceInputs"] = [ref]
        resp = self._c.evaluate(**req)
        out = []
        for r in resp.get("evaluationResults", []):
            span = (r.get("context") or {}).get("spanContext") or {}
            err = r.get("errorCode")
            out.append(EvaluationResult(
                evaluator_id=r.get("evaluatorId", evaluator_id), label=r.get("label"), value=r.get("value"),
                explanation=r.get("explanation", ""), trace_id=span.get("traceId"),
                error=f"{err}: {r.get('errorMessage', '')}" if err else None,
                total_tokens=int((r.get("tokenUsage") or {}).get("totalTokens", 0))))
        return out

    def scores(self, evaluator_ids: list[str], session_spans: list[dict], **kw) -> dict[str, float | None]:
        """Mean value per evaluator across its results; None where every result was an error."""
        out = {}
        for eid in evaluator_ids:
            vals = [r.value for r in self.evaluate(eid, session_spans, **kw) if r.ok and r.value is not None]
            out[eid] = sum(vals) / len(vals) if vals else None
        return out
