"""AgentCore Runtime entrypoint for the delay-impact agent.

The payload is ``{"facts": {...}}``, built by the delay-impact Lambda. The agent has no tools:
everything it may talk about is in the facts, so it can't look anything else up or change
anything. The Lambda checks the answer (``delay_draft.check``) before a person sees it.
"""
from __future__ import annotations

import os

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent
from strands.models import BedrockModel

from truemargin.logistics.delay_draft import SYSTEM_PROMPT, prompt

app = BedrockAgentCoreApp()
MODEL_ID = os.environ["MODEL_ID"]


@app.entrypoint
def invoke(payload: dict) -> dict:
    tags = {"truemargin.agent": "delay_impact"}       # day 28: read back by truemargin/ops/telemetry.py
    if (payload.get("facts") or {}).get("shipmentRef"):
        tags["truemargin.shipment_ref"] = str(payload["facts"]["shipmentRef"])
    agent = Agent(model=BedrockModel(model_id=MODEL_ID, temperature=0.2, max_tokens=1200),
                  system_prompt=SYSTEM_PROMPT, tools=[], callback_handler=None, trace_attributes=tags)
    result = agent(prompt(payload["facts"]))
    return {"text": str(result)}


if __name__ == "__main__":
    app.run()
