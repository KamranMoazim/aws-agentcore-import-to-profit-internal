"""The container workflow's own steps (one Step Functions execution per container).

    wait       store the task token for a milestone; if it's already reached, send it back now
    overdue    the wait timed out: raise a flag, count the checks
    close_out  demurrage and detention days from the milestones, flagged for the invoice check
"""
from __future__ import annotations

import logging

from db import tracking_repo, tracking_service
from db.tracking_aws import send_tokens
from truemargin.logistics.milestones import Milestone

log = logging.getLogger()
log.setLevel(logging.INFO)
_db = None
_sfn = None


def clients():
    global _db, _sfn
    if _db is None:
        import boto3

        from db.runtime import data_api_from_env
        _db, _sfn = data_api_from_env(), boto3.client("stepfunctions")
    return _db, _sfn


def handler(event, _context=None, *, db=None, sfn=None):
    if db is None:
        db, sfn = clients()
    action = event["action"]
    cid = int(event["containerId"])
    if action == "wait":
        m = Milestone(event["milestone"])
        token = tracking_repo.wait_for(db, cid, m, event["token"])
        if token:
            send_tokens(sfn, [(token, tracking_service.reached_output(db, cid, m))])
            return {"released": True}
        return {"released": False}
    if action == "overdue":
        return tracking_service.overdue(db, cid, Milestone(event["milestone"]), int(event.get("waitedSeconds", 0)))
    if action == "close_out":
        return tracking_service.close_out(db, cid)
    raise ValueError(f"unknown action {action}")
