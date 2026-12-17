"""POST /webhooks/terminal49: Terminal49's webhook notifications.

No IAM on this route: Terminal49 can't sign AWS requests. The HMAC signature over the raw body
is the authentication, checked before the body is parsed. Duplicates are expected (Terminal49
retries until it gets a 2xx), and harmless: events are keyed by their own id.
"""
from __future__ import annotations

import json
import logging
import os

from db import delay_service, tracking_service
from db.runtime import data_api_from_env
from db.tracking_aws import send_tokens, start_execution, terminal49_secret
from integrations.terminal49 import webhooks
from integrations.terminal49.client import Terminal49

log = logging.getLogger()
log.setLevel(logging.INFO)
_db = None
_sfn = None


def clients():
    global _db, _sfn
    if _db is None:
        import boto3
        _db, _sfn = data_api_from_env(), boto3.client("stepfunctions")
    return _db, _sfn


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def handler(event, _context=None, *, db=None, sfn=None, secret=None, client=None, events=None):
    secret = secret if secret is not None else terminal49_secret()
    body = webhooks.raw_body(event)
    try:
        webhooks.verify(secret.get("webhook_secret", ""), body, webhooks.header(event, webhooks.SIGNATURE_HEADER))
    except webhooks.BadSignature as e:
        log.warning("refused webhook: %s", e)
        return _resp(401, {"error": "bad signature"})
    try:
        n = webhooks.parse(body)
    except (ValueError, KeyError) as e:
        return _resp(400, {"error": f"not a Terminal49 notification: {e}"})
    if db is None:
        import boto3
        db, sfn = clients()
        events = events or boto3.client("events")
    if client is None and secret.get("api_key"):
        client = Terminal49(secret["api_key"])
    arn = os.environ.get("STATE_MACHINE_ARN", "")
    out = tracking_service.apply_notification(
        db, n, client=client, start=(lambda c: start_execution(sfn, arn, c)) if arn else None)
    send_tokens(sfn, [(t, tracking_service.reached_output(db, c.id, _m(m))) for m, t, c in out.tokens])
    delayed = delay_service.after_tracking(db, out, events)
    log.info("notification %s %s: %s; new delays %s", n.id, n.event, out.summary(), len(delayed))
    return _resp(200, {"id": n.id, **out.summary(), "delays": [d["delayKey"] for d in delayed]})


def _m(value: str):
    from truemargin.logistics.milestones import Milestone
    return Milestone(value)
