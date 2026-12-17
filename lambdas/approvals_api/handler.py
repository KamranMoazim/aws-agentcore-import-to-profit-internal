"""What the approver sees, and their decision.

    GET  /exceptions/{id}/approval    the approval packet: the numbers, the agent's proposal, every
                                      piece of evidence it cites, the diff, what the decision rights
                                      said, what approving does, who decided similar cases, and where
                                      on the page each cited value is
    POST /exceptions/{id}/approval    {"decision": approve | edit | reject | escalate, "note",
                                       "packetHash", "fills", "resolution", "details"}

On the inbox's Cognito-authorized API. The decision is written to the database first (a decision
record, the approval, the exception's transition), then handed back to the waiting workflow.
Sending it twice is safe: a repeat only resends. A decision taken on a packet that has changed
since it was shown is refused, so an approval always means "I saw this, and I agree".
"""
from __future__ import annotations

import json
import os

from db import approvals_aws, approvals_repo, exceptions_repo
from db.runtime import data_api_from_env
from truemargin.approvals import rights
from truemargin.exceptions.people import actor_from

_db = None
_sfn = None
_s3 = None
STATUS = {"forbidden": 403, "state": 409, "changed": 409, "invalid": 422}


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


def presign():
    global _s3
    bucket = os.environ.get("DOCUMENT_BUCKET")
    if not bucket:
        return None
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return approvals_aws.presigner(_s3, bucket)


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body": json.dumps(body, default=str)}


def handler(event, _context=None):
    route = event.get("routeKey", "")
    actor = actor_from(event)
    if actor is None:
        return _resp(401, {"errors": ["sign in"]})
    if not actor.roles:
        return _resp(403, {"errors": ["your account has no role yet; ask the controller to add you to a group"]})
    raw_id = (event.get("pathParameters") or {}).get("id", "")
    if not raw_id.isdigit():
        return _resp(400, {"errors": ["exception id must be a number"]})
    ex_id = int(raw_id)
    db = database()
    try:
        row = exceptions_repo.get(db, ex_id)
    except exceptions_repo.NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    waiting = approvals_repo.latest_approval(db, ex_id)
    allowed = {row["owner_role"], "controller"} | ({waiting["required_role"]} if waiting else set())
    if not allowed & set(actor.roles):
        return _resp(403, {"errors": [f"this exception belongs to {row['owner_role']}"]})

    if route == "GET /exceptions/{id}/approval":
        try:
            return _resp(200, approvals_repo.packet(db, ex_id, actor, presign=presign()))
        except rights.Refused as r:
            return _resp(STATUS.get(r.kind, 422), {"errors": [str(r)]})
    if route == "POST /exceptions/{id}/approval":
        try:
            body = json.loads(event.get("body") or "{}")
        except json.JSONDecodeError:
            return _resp(400, {"errors": ["body is not JSON"]})
        if not isinstance(body, dict) or not all(isinstance(body.get(k) or {}, dict) for k in ("fills", "details")):
            return _resp(400, {"errors": ["body must be an object; fills and details must be objects"]})
        if not isinstance(body.get("packetHash"), str):
            return _resp(400, {"errors": ["packetHash: say which packet you decided on"]})
        try:
            res = approvals_repo.decide(
                db, ex_id, actor, decision=str(body.get("decision", "")), packet_hash_seen=body["packetHash"],
                note=str(body.get("note", "")), fills=body.get("fills") or {},
                resolution=body.get("resolution") or None,
                details=body.get("details") if isinstance(body.get("details"), dict) else None)
        except rights.Refused as r:
            return _resp(STATUS.get(r.kind, 422), {"errors": [str(r)]})
        resumed = res["resumed"]
        if not resumed and approvals_aws.send(sfn_client(), res["token"], res["output"]):
            approvals_repo.mark_resumed(db, res["approvalId"])
            resumed = True
        return _resp(200, {**res["output"], "repeat": res["repeat"], "workflowResumed": resumed})
    return _resp(404, {"errors": [f"no route {route}"]})
