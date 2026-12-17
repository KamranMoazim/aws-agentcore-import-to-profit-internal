"""Letters to suppliers: the agent drafts, a person reads, edits and sends.

    POST /exceptions/{id}/letters   {"kind": "debit_note"}   ask the agent for a draft; 202
    GET  /exceptions/{id}/letters                              the drafts and letters, newest first
    POST /letters/{id}/send         {"subjectEn": ..., ...}    a person approves (with edits) and it goes
    POST /letters/{id}/reject       {"reason": "..."}          a person says no

On the inbox's Cognito-authorized API. The agent runs in its own worker (this code, `worker`) with the
person's token, like triage. Sending is the only path to SES in the whole stack: this Lambda's role may
send from one address, and the recipient is never taken from the request or the draft, only from the
supplier master, inside send_begin.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
import uuid

from db import agent_switch_aws, agent_switch_repo, comms_repo, exceptions_repo
from db.runtime import data_api_from_env
from truemargin.comms import letters
from truemargin.exceptions import lifecycle
from truemargin.exceptions.people import actor_from, bearer

_db = None
_lambda = None
_ses = None
OPENER = urllib.request.urlopen
EDIT_FIELDS = {"subjectEn": "subject_en", "bodyEn": "body_en", "subjectZh": "subject_zh", "bodyZh": "body_zh"}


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


def ses():
    global _ses
    if _ses is None:
        import boto3
        _ses = boto3.client("sesv2")
    return _ses


def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def _body(event) -> dict:
    try:
        out = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return {}
    return out if isinstance(out, dict) else {}


def letter_view(r: dict) -> dict:
    return {"id": r["id"], "exceptionId": r["exception_id"], "kind": r["kind"], "status": r["status"],
            "language": r["language"], "supplierCode": r["supplier_code"], "draftedBy": r["drafted_by"],
            "draft": {"subjectEn": r["draft_subject_en"], "bodyEn": r["draft_body_en"],
                      "subjectZh": r["draft_subject_zh"], "bodyZh": r["draft_body_zh"]},
            "sent": {"subjectEn": r.get("subject_en"), "bodyEn": r.get("body_en"), "subjectZh": r.get("subject_zh"),
                     "bodyZh": r.get("body_zh"), "to": r.get("to_address"), "edited": r.get("edited")}
            if r.get("decided_by") and r["status"] != "rejected" else None,
            "decidedBy": r.get("decided_by"), "rejectReason": r.get("reject_reason"),
            "failure": r.get("failure"), "createdAt": r.get("created_at"), "sentAt": r.get("sent_at")}


def email_content(r: dict) -> dict:
    """One email: English first, then the Chinese version under a rule when the supplier gets one."""
    subject, body = r["subject_en"], r["body_en"]
    if r["language"] == "en+zh":
        subject = f"{r['subject_en']} / {r['subject_zh']}"
        body = f"{r['body_en']}\n\n{'-' * 40}\n\n{r['body_zh']}"
    return {"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"},
                       "Body": {"Text": {"Data": body, "Charset": "UTF-8"}}}}


def send_email(r: dict) -> str:
    out = ses().send_email(FromEmailAddress=os.environ["FROM_ADDRESS"],
                           Destination={"ToAddresses": [r["to_address"]]},
                           Content=email_content(r),
                           EmailTags=[{"Name": "letter", "Value": str(r["id"])}])
    return out["MessageId"]


def _exception_route(event, actor, db, route: str) -> dict:
    raw_id = (event.get("pathParameters") or {}).get("id", "")
    if not raw_id.isdigit():
        return _resp(400, {"errors": ["exception id must be a number"]})
    try:
        row = exceptions_repo.get(db, int(raw_id))
    except exceptions_repo.NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    if not actor.is_controller and row["owner_role"] not in actor.roles:
        return _resp(403, {"errors": [f"this exception belongs to {row['owner_role']}"]})
    if route == "GET /exceptions/{id}/letters":
        return _resp(200, {"items": [letter_view(r) for r in comms_repo.letters_for(db, row["id"])]})

    kind = _body(event).get("kind", "")
    try:
        k = letters.get(kind)
    except letters.LetterError as e:
        return _resp(400, {"errors": [str(e)]})
    if row["type"] not in k.exception_types:
        return _resp(400, {"errors": [f"a {k.title.lower()} is not written for a {row['type']} exception"]})
    facts = comms_repo.letter_facts(db, row["id"], kind)
    if facts["missing"]:
        return _resp(409, {"errors": [f"the letter can't be written yet: {', '.join(facts['missing'])} missing"]})
    if agent_switch_aws.agents_drained():             # day 29: agents are stopped; a person writes it
        return _resp(409, {"errors": [agent_switch_aws.MESSAGE], "drained": True})
    token = bearer(event)
    if not token:
        return _resp(401, {"errors": ["sign in again"]})
    lambda_client().invoke(FunctionName=os.environ["WORKER_FUNCTION"], InvocationType="Event",
                           Payload=json.dumps({"exceptionId": row["id"], "kind": kind, "askedBy": actor.id,
                                               "token": token}).encode())
    return _resp(202, {"asked": True, "exceptionId": row["id"], "kind": kind,
                       "message": "The draft will appear on the exception. Nothing is sent until a person sends it."})


def _letter_route(event, actor, db, route: str) -> dict:
    raw_id = (event.get("pathParameters") or {}).get("id", "")
    if not raw_id.isdigit():
        return _resp(400, {"errors": ["letter id must be a number"]})
    letter_id = int(raw_id)
    body = _body(event)
    try:
        if route == "POST /letters/{id}/reject":
            return _resp(200, letter_view(comms_repo.reject(db, letter_id, actor, body.get("reason", ""))))
        edits = {EDIT_FIELDS[k]: v for k, v in body.items() if k in EDIT_FIELDS and isinstance(v, str)}
        row = comms_repo.send_begin(db, letter_id, actor, edits)
    except comms_repo.NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except comms_repo.Refused as e:
        return _resp(409, {"errors": [str(e)]})
    try:
        message_id = send_email(row)
    except Exception as e:                  # SES said no: the letter waits, and only its approver retries it
        failed = comms_repo.mark_failed(db, letter_id, f"{type(e).__name__}: {e}")
        return _resp(502, {"errors": ["the email did not go; try again"], "letter": letter_view(failed)})
    return _resp(200, letter_view(comms_repo.mark_sent(db, letter_id, message_id)))


def handler(event, _context=None):
    route = event.get("routeKey", "")
    actor = actor_from(event)
    if actor is None:
        return _resp(401, {"errors": ["sign in"]})
    db = database()
    if route in ("GET /exceptions/{id}/letters", "POST /exceptions/{id}/letters"):
        return _exception_route(event, actor, db, route)
    if route in ("POST /letters/{id}/send", "POST /letters/{id}/reject"):
        return _letter_route(event, actor, db, route)
    return _resp(404, {"errors": [f"no route {route}"]})


def runtime_url(runtime_arn: str, region: str) -> str:
    return (f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/"
            f"{urllib.parse.quote(runtime_arn, safe='')}/invocations?qualifier=DEFAULT")


def invoke_agent(token: str, exception_id: int, kind: str) -> dict:
    session = f"comms-{exception_id}-{uuid.uuid4().hex}"
    req = urllib.request.Request(
        runtime_url(os.environ["AGENT_RUNTIME_ARN"], os.environ.get("AWS_REGION", "us-east-1")),
        data=json.dumps({"exceptionId": exception_id, "kind": kind}).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session})
    with OPENER(req, timeout=110) as r:
        return json.loads(r.read() or b"{}")


def worker(event, _context=None):
    """Run the agent once; say on the exception whether a draft is waiting."""
    db = database()
    ex_id, kind = int(event["exceptionId"]), event["kind"]
    title = letters.get(kind).title
    if agent_switch_aws.agents_drained():             # day 29: stopped after the ask was queued
        return agent_switch_repo.note_drained(db, ex_id, "agent:supplier-comms", event.get("askedBy"))
    try:
        answer = invoke_agent(event["token"], ex_id, kind)
        drafts = [r for r in comms_repo.letters_for(db, ex_id) if r["kind"] == kind and r["status"] == "drafted"]
        note = (f"{title} drafted for a person to read and send." if drafts else
                f"The agent did not store a {title.lower()}: "
                f"{(answer.get('text') or 'no reason given').strip()[:500]}")
        details = {"askedBy": event.get("askedBy"), "toolCalls": answer.get("toolCalls"),
                   "letterId": drafts[0]["id"] if drafts else None}
    except Exception as e:
        note, details = f"The letter agent did not answer ({type(e).__name__}). Nothing was drafted.", \
            {"askedBy": event.get("askedBy")}
    exceptions_repo.act(db, ex_id, lifecycle.Event("comment", note=note, details=details),
                        lifecycle.Actor("agent:supplier-comms", "agent"))
    return {"exceptionId": ex_id, "commented": True}
