"""The AWS side of tracking that more than one Lambda needs: secrets, task tokens, executions."""
from __future__ import annotations

import json
import logging
import os
import re

log = logging.getLogger(__name__)
_secret: dict | None = None


def terminal49_secret() -> dict:
    """{'api_key': ..., 'webhook_secret': ...} from Secrets Manager, read once per container."""
    global _secret
    if _secret is None:
        import boto3
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["T49_SECRET_ARN"])["SecretString"]
        _secret = json.loads(raw or "{}")
    return _secret


def send_tokens(sfn, tokens) -> int:
    """Send each released task token back once. A token whose wait already timed out is
    refused by Step Functions; the workflow has looped and stored a fresh one, which the same
    event already released, so the refusal is harmless."""
    sent = 0
    for item in tokens:
        token, output = item
        try:
            sfn.send_task_success(taskToken=token, output=json.dumps(output))
            sent += 1
        except sfn.exceptions.TaskTimedOut:
            log.info("task token already timed out")
        except sfn.exceptions.InvalidToken:
            log.warning("invalid task token")
    return sent


def execution_name(shipment_ref: str, container_number: str) -> str:
    """One execution per container and booking. Step Functions refuses a second execution with
    the same name, which makes starting it idempotent."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", f"{shipment_ref}-{container_number}")[:80]


def start_execution(sfn, state_machine_arn: str, container) -> str:
    name = execution_name(container.shipment_ref, container.number)
    try:
        sfn.start_execution(stateMachineArn=state_machine_arn, name=name,
                            input=json.dumps({"containerId": container.id, "shipmentRef": container.shipment_ref,
                                              "containerNumber": container.number}))
    except sfn.exceptions.ExecutionAlreadyExists:
        log.info("execution %s already exists", name)
    return name
