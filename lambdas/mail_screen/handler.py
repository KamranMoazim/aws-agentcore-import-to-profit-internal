"""Screen every inbound email for a request to pay a supplier somewhere new.

Input is the EventBridge "Object Created" event for ``mail/<id>`` in the inbox bucket, the same
event the document workflow reads. This Lambda only reads the email and the supplier master, and
writes two things: a vendor_bank_change exception and its report row. It has no SES, payment or
model rights. The screen is rules, not a model: a model that can be talked into "this one is fine"
is the wrong thing to put between an email and a payment.

What a flagged email changes: the payee is held from every payment run while the exception is open
(day 26 reads it), and a person calls back on the number from the supplier master.
"""
from __future__ import annotations

import logging

from db import comms_repo, documents_repo
from db.runtime import data_api_from_env
from truemargin import mail
from truemargin.comms import bank_change

log = logging.getLogger()
_db = None
_s3 = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def screen_raw(db, raw: bytes, key: str) -> dict:
    msg = mail.parse(raw)
    message_id = documents_repo.record_message(db, msg, key)       # the same row doc_intake records
    if msg.infected:
        return {"messageId": message_id, "flagged": False, "skipped": "SES virus verdict FAIL"}
    body = bank_change.read(raw)
    result = bank_change.screen(body, set(comms_repo.supplier_domains(db)))
    if not result.flagged:
        return {"messageId": message_id, "flagged": False}
    ex_id, created = comms_repo.report_bank_change(db, message_id, body, result)
    log.warning("bank change request flagged: message %s, exception %s", message_id, ex_id)
    return {"messageId": message_id, "flagged": True, "exceptionId": ex_id, "created": created,
            "signals": list(result.signals)}


def handler(event, _context=None):
    detail = event.get("detail", {})
    key = detail["object"]["key"]
    if not key.startswith("mail/"):
        return {"skipped": f"{key} is not an email"}
    raw = s3().get_object(Bucket=detail["bucket"]["name"], Key=key)["Body"].read()
    return screen_raw(database(), raw, key)
