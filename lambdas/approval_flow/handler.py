"""The approval workflow's own steps (truemargin_stack/approvals.py).

    request   a waitForTaskToken step: store the token on the pending approval (and move the
              exception to awaiting_approval the first time). If a person already decided and the
              workflow never heard, or there is nothing left to approve, send the token back at once.
    overdue   the wait ran out: say so on the exception, once per wait, and wait again

It never decides anything: decisions come only from a person through the approval API.
"""
from __future__ import annotations

from db import approvals_aws, approvals_repo, exceptions_repo
from db.runtime import data_api_from_env
from truemargin.exceptions import lifecycle

_db = None
_sfn = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def sfn_client():
    global _sfn
    if _sfn is None:
        import boto3
        _sfn = boto3.client("stepfunctions")
    return _sfn


def handler(event, _context=None):
    db = database()
    action = event.get("action")
    ex_id = int(event["exceptionId"])
    route = event.get("route") or {}
    if action == "request":
        res = approvals_repo.request(
            db, exception_id=ex_id, proposal_record_id=int(event["proposalRecordId"]), task_token=event["token"],
            execution_name=event["executionName"], requested_by=route.get("requestedBy") or approvals_repo.PROPOSER,
            required_role=route.get("requiredRole"), escalated_from=route.get("escalatedFrom"))
        if "decided" in res:
            if approvals_aws.send(sfn_client(), event["token"], res["decided"]):
                approvals_repo.mark_resumed(db, res["decided"]["approvalId"])
        elif "closed" in res:
            approvals_aws.send(sfn_client(), event["token"], {"decision": "closed", "reason": res["closed"]})
        return res
    if action == "overdue":
        a = approvals_repo.latest_approval(db, ex_id)
        if a is None or a["status"] != "pending":
            return {"overdue": False}
        exceptions_repo.act(db, ex_id, lifecycle.Event(
            "comment", note=f"The approval has waited {event.get('waitedDays', '')} days for the "
                            f"{a['required_role'].replace('_', ' ')}.".replace("  ", " "),
            details={"overdueApprovalId": a["id"]}), approvals_repo.APPROVALS)
        return {"overdue": True, "approvalId": a["id"]}
    raise ValueError(f"unknown action {action!r}")
