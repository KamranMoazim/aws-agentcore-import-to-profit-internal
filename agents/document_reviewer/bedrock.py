"""The model behind the reviewer: Bedrock Converse with a pinned model ID.

No temperature: Claude Sonnet 5 rejects sampling parameters (temperature, top_p, top_k) with a
400, so repeatability comes from the pinned model, the fixed prompt and the tools, not sampling.
"""
from __future__ import annotations

MODEL_ID = "us.anthropic.claude-sonnet-5"      # pinned; a new version goes through the day 27 gate
MAX_TOKENS = 1500


class ConverseModel:
    def __init__(self, client=None, model_id: str = MODEL_ID):
        if client is None:
            import boto3
            client = boto3.client("bedrock-runtime")
        self.client, self.model_id = client, model_id

    def converse(self, *, system: str, messages: list[dict], tools: list[dict]) -> dict:
        kwargs = {"modelId": self.model_id, "system": [{"text": system}], "messages": messages,
                  "inferenceConfig": {"maxTokens": MAX_TOKENS}}
        if tools:
            kwargs["toolConfig"] = {"tools": tools}
        return self.client.converse(**kwargs)
