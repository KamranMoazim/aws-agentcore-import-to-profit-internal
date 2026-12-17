"""AgentCore Runtime entrypoint for the supplier comms agent.

The payload is ``{"exceptionId": 2, "kind": "debit_note"}``. The Runtime has checked the caller's
Cognito access token; the same token goes to the comms Gateway, which serves two tools: read the
letter's facts, and store a draft. The agent's role has no SES, database or payment rights, and no
tool sends: what it makes is a draft that a person reads, edits and sends from the inbox.
"""
from __future__ import annotations

import os

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from mcp.client.streamable_http import streamablehttp_client
from strands import Agent
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient

from truemargin.comms import agent_contract

app = BedrockAgentCoreApp()
MODEL_ID = os.environ["MODEL_ID"]
GATEWAY_URL = os.environ["GATEWAY_URL"]


def _budget_hook(budget):
    from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

    class Budget(HookProvider):
        def register_hooks(self, registry: HookRegistry, **_):
            registry.add_callback(BeforeToolCallEvent, self.check)

        def check(self, event: BeforeToolCallEvent):
            if not budget.take():
                event.cancel_tool = f"Tool budget of {budget.limit} calls used. Stop and say what is still missing."
    return Budget()


@app.entrypoint
def invoke(payload: dict, context=None) -> dict:
    headers = {k.lower(): v for k, v in (getattr(context, "request_headers", None) or {}).items()}
    token = headers.get("authorization", "")
    budget = agent_contract.budget()
    gateway = MCPClient(lambda: streamablehttp_client(GATEWAY_URL, headers={"Authorization": token}))
    with gateway:
        agent = Agent(model=BedrockModel(model_id=MODEL_ID, temperature=0.2, max_tokens=3000),
                      system_prompt=agent_contract.SYSTEM_PROMPT, tools=gateway.list_tools_sync(),
                      hooks=[_budget_hook(budget)], callback_handler=None)
        result = agent(agent_contract.prompt(int(payload["exceptionId"]), payload["kind"]))
    return {"text": str(result), "toolCalls": budget.used}


if __name__ == "__main__":
    app.run()
