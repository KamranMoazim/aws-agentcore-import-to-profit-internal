"""EventBridge "Shipment Delayed" -> who it hurts, and the agent's draft for a person to review.

The rule already decided that the shipment is late (db.delay_repo.detect). This Lambda reads
open orders and stock from Shopify, works out which orders now ship late (code, not the model),
then asks the delay-impact agent on AgentCore Runtime to explain it. The agent's answer is
checked against the facts before it is stored. Nothing is sent to a customer.
"""
from __future__ import annotations

import json
import logging
import os
import uuid

from db import agent_switch_aws, delay_service

log = logging.getLogger()
log.setLevel(logging.INFO)
_db = None
_secret: dict | None = None


def shopify_secret() -> dict:
    """{'shop': ..., 'token': ...} from Secrets Manager, read once per container."""
    global _secret
    if _secret is None:
        import boto3
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["SHOPIFY_SECRET_ARN"])["SecretString"]
        _secret = json.loads(raw or "{}")
    return _secret


def shop_from_secret():
    s = shopify_secret()
    if not (s.get("shop") and s.get("token")):
        return None
    from integrations.shopify.client import Shopify
    return Shopify(s["shop"], s["token"])


def agentcore_call(runtime_arn: str, delay_id: int, client=None):
    """InvokeAgentRuntime with the facts as the payload; returns the agent's text."""
    def call(facts: dict) -> str:
        nonlocal client
        if client is None:
            import boto3
            client = boto3.client("bedrock-agentcore")
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            runtimeSessionId=f"delay-impact-{delay_id}-{uuid.uuid4().hex}",   # 33+ characters
            contentType="application/json", accept="application/json",
            payload=json.dumps({"facts": facts}, default=str).encode())
        body = resp["response"].read()
        data = json.loads(body)
        return data["text"] if isinstance(data, dict) else str(data)
    return call


def handler(event, _context=None, *, db=None, shop=..., agent=...):
    detail = event.get("detail") or {}
    ref, delay_id = detail.get("shipmentRef"), detail.get("delayId")
    if not ref or not isinstance(delay_id, int):
        log.warning("not a Shipment Delayed event: %s", sorted(detail))
        return {"skipped": "bad event"}
    if db is None:
        global _db
        if _db is None:
            from db.runtime import data_api_from_env
            _db = data_api_from_env()
        db = _db
    if shop is ...:
        shop = shop_from_secret() if os.environ.get("SHOPIFY_SECRET_ARN") else None
    if agent is ...:
        arn = os.environ.get("AGENT_RUNTIME_ARN")
        # day 29: while drained the facts are stored for a person, as when no agent is configured
        agent = agentcore_call(arn, delay_id) if arn and not agent_switch_aws.agents_drained() else None
    out = delay_service.explain(db, delay_id, ref, shop, agent)
    log.info("delay %s on %s: %s", delay_id, ref, out["status"])
    return {"shipmentRef": ref, "delayId": delay_id, "impactId": out["impactId"], "status": out["status"],
            "lateOrders": len(out["facts"]["impact"]["lateOrders"])}
