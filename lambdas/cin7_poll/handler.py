"""Scheduled by EventBridge Scheduler: poll Cin7 Core for receipts and check them against the ASN.

Reads the Cin7 account id and application key from one Secrets Manager secret on every run
(a poll every 30 minutes; caching would save nothing worth the stale key after a rotation).
Until someone puts real values in the secret, the poll does nothing and says so.
The key is never logged: only the account id and the poll summary are.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

from db.runtime import data_api_from_env
from integrations.cin7 import poll
from integrations.cin7.client import Cin7Client, Credentials

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None
_secrets = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def secrets():
    global _secrets
    if _secrets is None:
        import boto3
        _secrets = boto3.client("secretsmanager")
    return _secrets


def credentials() -> Credentials:
    value = secrets().get_secret_value(SecretId=os.environ["CIN7_SECRET_ARN"])["SecretString"]
    return Credentials.from_secret_string(value)


def handler(event, _context=None, *, client: Cin7Client | None = None, now: datetime | None = None):
    creds = credentials()
    if not creds.configured:
        log.info(json.dumps({"cin7": "not_configured"}))
        return {"status": "not_configured"}
    result = poll.poll(database(), client or Cin7Client(creds), now or datetime.now(timezone.utc))
    log.info(json.dumps({"cin7Account": creds.account_id, **result}, default=str))
    return {"status": "ok", **result}
