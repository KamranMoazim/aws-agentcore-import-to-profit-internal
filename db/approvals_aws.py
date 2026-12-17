"""Day 24: the AWS calls around an approval: start the workflow, hand a decision back, link a file."""
from __future__ import annotations

import json
import logging
import re

log = logging.getLogger(__name__)
LINK_SECONDS = 300          # a document link in the approval packet works for five minutes


def execution_name(exception_id: int, proposal_record_id: int) -> str:
    """One workflow per proposal. Step Functions refuses a second execution with the same name."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", f"approval-{exception_id}-{proposal_record_id}")[:80]


def start(sfn, state_machine_arn: str, exception_id: int, proposal_record_id: int) -> str:
    name = execution_name(exception_id, proposal_record_id)
    try:
        sfn.start_execution(stateMachineArn=state_machine_arn, name=name,
                            input=json.dumps({"exceptionId": exception_id, "proposalRecordId": proposal_record_id,
                                              "executionName": name}))
    except sfn.exceptions.ExecutionAlreadyExists:
        log.info("approval %s already started", name)
    return name


def send(sfn, token: str | None, output: dict) -> bool:
    """Hand the decision back to the waiting workflow. False when the token is gone (the wait timed out
    and the workflow will ask again with a new token, and the database still holds the decision)."""
    if not token:
        return False
    try:
        sfn.send_task_success(taskToken=token, output=json.dumps(output, default=str))
        return True
    except (sfn.exceptions.TaskTimedOut, sfn.exceptions.InvalidToken, sfn.exceptions.TaskDoesNotExist):
        log.info("approval token no longer waiting; the workflow will collect the decision")
        return False


def presigner(s3, allowed_bucket: str):
    """A function (bucket, key) -> a GET link that lasts LINK_SECONDS, for the inbox's own bucket only."""
    def presign(bucket: str, key: str) -> str | None:
        if bucket != allowed_bucket or not key.startswith("documents/"):
            return None
        return s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key},
                                         ExpiresIn=LINK_SECONDS)
    return presign
