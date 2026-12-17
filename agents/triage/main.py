"""AgentCore Runtime entrypoint for the triage agent.

The payload is ``{"exceptionId": 12, "supplierCode": "FSLY"}``. The Runtime has already checked the
caller's Cognito access token; the same token goes on to the Gateway, which checks it again and
serves the six tools. The agent's role has no database, S3, payment or email rights: what it
learns comes through the read tools, and its only effect is a proposal a person decides.

Memory holds working notes per supplier, filtered by memory_rules before anything is written.
"""
from __future__ import annotations

import os

from bedrock_agentcore.memory import MemoryClient
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from mcp.client.streamable_http import streamablehttp_client
from strands import Agent
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient

from truemargin.triage import agent_contract, memory_rules

app = BedrockAgentCoreApp()
MODEL_ID = os.environ["MODEL_ID"]
GATEWAY_URL = os.environ["GATEWAY_URL"]
MEMORY_ID = os.environ["MEMORY_ID"]
memory = MemoryClient(region_name=os.environ.get("AWS_REGION", "us-east-1"))


def _budget_hook(budget: agent_contract.ToolBudget):
    """Cancel tool calls past the turn's budget (PLAN.md: 12 a turn)."""
    from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

    class Budget(HookProvider):
        def register_hooks(self, registry: HookRegistry, **_):
            registry.add_callback(BeforeToolCallEvent, self.check)

        def check(self, event: BeforeToolCallEvent):
            if not budget.take():
                event.cancel_tool = (f"Tool budget of {budget.limit} calls used. Stop, and say what a person "
                                     "still needs to check.")
    return Budget()


def _recall(supplier: str | None) -> str:
    if not supplier:
        return memory_rules.recall_preface([])
    try:
        found = memory.retrieve_memories(memory_id=MEMORY_ID, namespace=memory_rules.namespace(supplier),
                                         query="how this supplier's exceptions usually go", top_k=5)
    except Exception:                                  # memory is a convenience; triage works without it
        found = []
    return memory_rules.recall_preface([r.get("content", {}).get("text", "") for r in found if r])


def _keep(supplier: str | None, session: str, notes: list[str]) -> tuple[int, list]:
    kept, refused = memory_rules.keepable(notes)
    if supplier and kept:
        memory.create_event(memory_id=MEMORY_ID, actor_id=memory_rules.actor_id(supplier), session_id=session,
                            messages=[(n, "ASSISTANT") for n in kept])
    return len(kept), [why for _, why in refused]


@app.entrypoint
def invoke(payload: dict, context=None) -> dict:
    headers = {k.lower(): v for k, v in (getattr(context, "request_headers", None) or {}).items()}
    token = headers.get("authorization", "")
    supplier = payload.get("supplierCode")
    session = getattr(context, "session_id", None) or f"triage-{payload['exceptionId']}"
    budget = agent_contract.ToolBudget()
    gateway = MCPClient(lambda: streamablehttp_client(GATEWAY_URL, headers={"Authorization": token}))
    with gateway:
        agent = Agent(model=BedrockModel(model_id=MODEL_ID, temperature=0.1, max_tokens=2000),
                      system_prompt=agent_contract.SYSTEM_PROMPT, tools=gateway.list_tools_sync(),
                      hooks=[_budget_hook(budget)], callback_handler=None,
                      # day 28: what cost per shipment reads back from aws/spans (truemargin/ops/telemetry.py)
                      trace_attributes={"truemargin.agent": "triage",
                                        "truemargin.exception_id": str(payload["exceptionId"])})
        result = agent(agent_contract.prompt(payload["exceptionId"], supplier, _recall(supplier)))
    text, notes = agent_contract.notes_from(str(result))
    kept, refused = _keep(supplier, session, notes)
    return {"text": text, "toolCalls": budget.used, "notesKept": kept, "notesRefused": refused}


if __name__ == "__main__":
    app.run()
