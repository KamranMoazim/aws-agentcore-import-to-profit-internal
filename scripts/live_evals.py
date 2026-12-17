#!/usr/bin/env python3
"""Record the eval set against a deployed agent, so the gate can score it (day 27).

Not run in this build: nothing is deployed. Once an agent's runtime exists (day 7's delay-impact
agent; day 5's reviewer once its contract is met):

    AGENT_RUNTIME_ARN=arn:aws:bedrock-agentcore:...:runtime/truemargin_delay_impact-... \
        python3 scripts/live_evals.py --agent delay_impact [--judge]

For every case of that agent it invokes the runtime once with the case's input, and writes
evals/recordings/<pinned model id>/<agent>.json with the pinned model ID and the prompt
fingerprint, marked "captured": "live". A person reads the diff before committing it; the
committed file is what CodeBuild scores. With --judge it also asks AgentCore Evaluations for
Builtin.Helpfulness on each session's spans (read from the aws/spans log group) and stores the
score under "advisory": the judge advises the reviewer, the code checks decide the release.

The payload contract for agents that are interfaces today: {"case_id", "input"} in, and
{"text", "tool_calls", "proposal", "draft"} out, the shape the recordings use.

Day 22's triage agent and day 25's supplier comms agent are real. They take the payload in each case's
input ({"exceptionId", "supplierCode"} and {"exceptionId", "kind"}), read their evidence through the
Gateway from the database, and act through tools: a proposal, a settlement or a stored draft. Their
recordings are the runtime's reply plus every tool call with its input and result
(truemargin/evals/transcripts.py). So they are not recorded here yet: recording one means seeding the
case's exception, invoking the runtime, and reading each tool call's input and result from the
session's spans. Not built; [confirm] the span attributes that carry them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from truemargin.evals import cases as eval_cases  # noqa: E402
from truemargin.evals import gate, models  # noqa: E402
from truemargin.logistics import delay_draft  # noqa: E402


def invoke(client, runtime_arn: str, payload: dict, session_id: str) -> dict:
    resp = client.invoke_agent_runtime(agentRuntimeArn=runtime_arn, runtimeSessionId=session_id,
                                       payload=json.dumps(payload).encode())
    return json.loads(resp["response"].read())


def to_output(agent: str, raw: dict) -> dict:
    if agent == "delay_impact":
        return {"tool_calls": [], "proposal": {"action": "answer"}, "answer": delay_draft.parse(raw["text"])}
    return raw


def session_spans(logs, session_id: str) -> list[dict]:
    out, kw = [], {"logGroupName": "aws/spans", "filterPattern": f'"{session_id}"'}
    while True:
        page = logs.filter_log_events(**kw)
        out += [json.loads(e["message"]) for e in page.get("events", [])]
        if not page.get("nextToken"):
            return out
        kw["nextToken"] = page["nextToken"]


def main() -> None:
    import boto3

    from integrations.agentcore_evals import EvaluationsClient

    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True)
    ap.add_argument("--judge", action="store_true")
    a = ap.parse_args()
    pins = models.load()
    if a.agent in ("triage", "supplier_comms"):
        sys.exit(f"{a.agent} is recorded from a seeded database and its tool calls in the spans, which this "
                 "script does not do yet; see the docstring")
    runtime_arn = os.environ["AGENT_RUNTIME_ARN"]
    rt = boto3.client("bedrock-agentcore")
    outputs, advisory = {}, {}
    for case in [c for c in eval_cases.load() if c.agent == a.agent]:
        sid = f"eval-{case.id}-{uuid.uuid4().hex}"          # 33+ characters, one session per case
        payload = {"facts": case.input["facts"]} if a.agent == "delay_impact" else {"case_id": case.id, "input": case.input}
        outputs[case.id] = to_output(a.agent, invoke(rt, runtime_arn, payload, sid))
        print(f"recorded {case.id}")
        if a.judge:
            time.sleep(60)                                    # spans reach the log group after a delay
            spans = session_spans(boto3.client("logs"), sid)
            advisory[case.id] = EvaluationsClient(rt).scores(["Builtin.Helpfulness"], spans)
    pin = pins.agents[a.agent]
    path = gate.recording_path(gate.RECORDINGS, pin.model_id, a.agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"agent": a.agent, "model_id": pin.model_id,
                                "prompt_fingerprint": models.prompt_fingerprint(a.agent, pins),
                                "recorded_on": time.strftime("%Y-%m-%d"), "captured": "live",
                                "outputs": outputs, "advisory": advisory}, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {path.relative_to(ROOT)}: review the diff, then run scripts/run_evals.py")


if __name__ == "__main__":
    main()
