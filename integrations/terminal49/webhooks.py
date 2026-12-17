"""Terminal49 webhook notifications: verify, then parse.

Terminal49 signs the raw request body with the webhook's secret (HMAC-SHA256, hex) and sends it
in ``X-T49-Webhook-Signature``. Verify the bytes exactly as received, before any JSON parsing,
and compare in constant time. A notification's ``data.id`` is stable across retries, so it is
the idempotency key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass

SIGNATURE_HEADER = "x-t49-webhook-signature"


class BadSignature(Exception):
    pass


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, signature: str | None) -> None:
    if not secret:
        raise BadSignature("no webhook secret configured")
    if not signature:
        raise BadSignature("missing signature header")
    if not hmac.compare_digest(sign(secret, body), signature.strip().lower()):
        raise BadSignature("signature does not match the body")


def raw_body(api_event: dict) -> bytes:
    """API Gateway HTTP API (payload v2) may base64 the body. Signatures cover the original bytes."""
    body = api_event.get("body") or ""
    return base64.b64decode(body) if api_event.get("isBase64Encoded") else body.encode()


def header(api_event: dict, name: str) -> str | None:
    for k, v in (api_event.get("headers") or {}).items():
        if k.lower() == name:
            return v
    return None


@dataclass(frozen=True)
class Notification:
    id: str
    event: str                 # e.g. container.transport.vessel_departed
    created_at: str
    reference_type: str | None  # transport_event, tracking_request, shipment, container
    reference_id: str | None
    included: list[dict]
    raw: dict

    def find(self, type_: str, id_: str | None = None) -> dict | None:
        for r in self.included:
            if r.get("type") == type_ and (id_ is None or r.get("id") == id_):
                return r
        return None

    def all(self, type_: str) -> list[dict]:
        return [r for r in self.included if r.get("type") == type_]


def parse(body: bytes) -> Notification:
    doc = json.loads(body)
    d = doc["data"]
    if d.get("type") != "webhook_notification":
        raise ValueError(f"not a webhook notification: {d.get('type')}")
    a = d.get("attributes", {})
    ref = ((d.get("relationships") or {}).get("reference_object") or {}).get("data") or {}
    return Notification(id=d["id"], event=a.get("event", ""), created_at=a.get("created_at", ""),
                        reference_type=ref.get("type"), reference_id=ref.get("id"),
                        included=doc.get("included", []), raw=doc)
