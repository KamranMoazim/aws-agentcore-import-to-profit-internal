# AgentCore Evaluations fixtures (day 27)

Written by hand from the documented shapes, **not captured from a live account**:

- `evaluate.*.json`: responses of the data-plane `Evaluate` operation (boto3 `bedrock-agentcore`,
  `evaluate`), shaped like the botocore service model: `evaluationResults[]` with `value`, `label`,
  `explanation`, `context.spanContext`, `tokenUsage`, or `errorCode` and `errorMessage`.
- `code_evaluator_event.*.json`: the event AgentCore sends a code-based (Lambda) evaluator:
  `schemaVersion`, `evaluatorId`, `evaluationLevel`, `evaluationInput.sessionSpans`,
  `evaluationTarget.traceIds`.
- `session_spans.triage.json`: spans as OpenTelemetry GenAI records (`execute_tool <name>`,
  `gen_ai.tool.name`, resource `service.name` = `<runtime name>.DEFAULT`). The exact attribute names
  Strands writes on AgentCore Runtime are [confirm] against a real trace.

`scripts/live_evals.py` records real ones once the agents are deployed.
