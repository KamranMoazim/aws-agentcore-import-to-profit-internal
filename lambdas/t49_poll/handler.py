"""Scheduled poll of Terminal49 (EventBridge Scheduler). The free plan has no webhooks, so this
is how events arrive until there is a paid plan; with webhooks on, it is the safety net."""
from __future__ import annotations

import logging
import os

from db import delay_service, tracking_service
from db.tracking_aws import send_tokens, start_execution, terminal49_secret
from integrations.terminal49.client import Terminal49
from truemargin.logistics.milestones import Milestone

log = logging.getLogger()
log.setLevel(logging.INFO)


def handler(_event, _context=None, *, db=None, sfn=None, client=None, events=None):
    if client is None:
        key = terminal49_secret().get("api_key")
        if not key:
            log.info("Terminal49 API key not set yet; nothing to poll")
            return {"skipped": "no api key"}
        client = Terminal49(key)
    if db is None:
        import boto3

        from db.runtime import data_api_from_env
        db, sfn = data_api_from_env(), boto3.client("stepfunctions")
        events = events or boto3.client("events")
    arn = os.environ.get("STATE_MACHINE_ARN", "")
    out = tracking_service.poll(db, client, start=(lambda c: start_execution(sfn, arn, c)) if arn else None)
    send_tokens(sfn, [(t, tracking_service.reached_output(db, c.id, Milestone(m))) for m, t, c in out.tokens])
    summary = {**out.summary(), "delays": [d["delayKey"] for d in delay_service.after_tracking(db, out, events)]}
    log.info("poll: %s", summary)
    return summary
