"""Ask the triage agent about an exception, and read what it proposed.

    POST /exceptions/{id}/triage      ask the agent; 202, and its answer lands on the exception as a comment
    GET  /exceptions/{id}/decisions   the decision records for it, and whether the chain holds

On the inbox's Cognito-authorized API. An agent turn can outlast the HTTP API's 30-second limit,
so the request starts a worker (this code, `worker`) asynchronously and returns. The person's own
access token goes with it to the agent's Runtime, which checks it, and from there to the Gateway,
which checks it again: one identity from the click to the tool call, and no stored credential
anywhere on the path. The token lives no longer than Cognito's access-token lifetime.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
import uuid

from db import agent_switch_aws, agent_switch_repo, exceptions_repo, triage_repo
from db.runtime import data_api_from_env
from truemargin.exceptions import lifecycle
from truemargin.exceptions.people import actor_from, bearer

_db = None
_lambda = None
OPENER = urllib.request.urlopen


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def lambda_client():
    global _lambda
    if _lambda is None:
        import boto3
        _lambda = boto3.client("lambda")
    return _lambda


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def runtime_url(runtime_arn: str, region: str) -> str:
    return (f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/"
            f"{urllib.parse.quote(runtime_arn, safe='')}/invocations?qualifier=DEFAULT")


def invoke_agent(token: str, exception_id: int, supplier_code: str | None) -> dict:
    session = f"triage-{exception_id}-{uuid.uuid4().hex}"          # at least 33 characters
    req = urllib.request.Request(
        runtime_url(os.environ["AGENT_RUNTIME_ARN"], os.environ.get("AWS_REGION", "us-east-1")),
        data=json.dumps({"exceptionId": exception_id, "supplierCode": supplier_code}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session})
    with OPENER(req, timeout=110) as r:
        return json.loads(r.read() or b"{}")


def handler(event, _context=None):
    route = event.get("routeKey", "")
    actor = actor_from(event)
    if actor is None:
        return _resp(401, {"errors": ["sign in"]})
    raw_id = (event.get("pathParameters") or {}).get("id", "")
    if not raw_id.isdigit():
        return _resp(400, {"errors": ["exception id must be a number"]})
    db = database()
    try:
        row = exceptions_repo.get(db, int(raw_id))
    except exceptions_repo.NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    if not actor.is_controller and row["owner_role"] not in actor.roles:
        return _resp(403, {"errors": [f"this exception belongs to {row['owner_role']}"]})

    if route == "GET /exceptions/{id}/decisions":
        rs = triage_repo.records(db, row["id"])
        return _resp(200, {"items": [{"id": r["id"], "kind": r["kind"], "actor": r["actor"], "body": r["body"],
                                      "evidence": r["evidence"], "hash": r["hash"], "prevHash": r["prev_hash"],
                                      "at": r["created_at"]} for r in rs],
                           "chain": triage_repo.verify_chain(db)})
    if route == "POST /exceptions/{id}/triage":
        if row["status"] != "open":
            return _resp(409, {"errors": [f"the agent proposes only on open exceptions; this one is {row['status']}"]})
        if agent_switch_aws.agents_drained():         # day 29: agents are stopped; the owner decides
            return _resp(409, {"errors": [agent_switch_aws.MESSAGE], "drained": True})
        token = bearer(event)
        if not token:
            return _resp(401, {"errors": ["sign in again"]})
        lambda_client().invoke(FunctionName=os.environ["WORKER_FUNCTION"], InvocationType="Event",
                               Payload=json.dumps({"exceptionId": row["id"], "supplierCode": row.get("supplier_code"),
                                                   "askedBy": actor.id, "token": token}).encode())
        return _resp(202, {"asked": True, "exceptionId": row["id"],
                           "message": "The agent's answer will appear on the exception; it proposes, a person decides."})
    return _resp(404, {"errors": [f"no route {route}"]})


def worker(event, _context=None):
    """Run the agent once and put its answer on the exception as the agent's comment."""
    db = database()
    ex_id = int(event["exceptionId"])
    if agent_switch_aws.agents_drained():             # day 29: stopped after the ask was queued
        return agent_switch_repo.note_drained(db, ex_id, triage_repo.AGENT.id, event.get("askedBy"))
    try:
        answer = invoke_agent(event["token"], ex_id, event.get("supplierCode"))
        note = (answer.get("text") or "The agent gave no answer.").strip()[:2000]
        details = {"askedBy": event.get("askedBy"), "toolCalls": answer.get("toolCalls"),
                   "notesKept": answer.get("notesKept", 0)}
    except Exception as e:                           # the agent is advice: say it failed, change nothing else
        note, details = f"The triage agent did not answer ({type(e).__name__}). Nothing was proposed.", \
            {"askedBy": event.get("askedBy")}
    exceptions_repo.act(db, ex_id, lifecycle.Event("comment", note=note, details=details), triage_repo.AGENT)
    return {"exceptionId": ex_id, "commented": True}
