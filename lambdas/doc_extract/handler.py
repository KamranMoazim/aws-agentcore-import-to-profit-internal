"""Start a Bedrock Data Automation job for one document, poll it, or record that it failed.

Three entry points in one package, deployed as three functions so each role holds only the
permissions its step needs:

* ``start``: InvokeDataAutomationAsync with the TrueMargin project, output under
  ``bda-output/<documentId>/``. The client token makes a Step Functions retry return the same
  job instead of paying for a second one.
* ``check``: GetDataAutomationStatus. The workflow waits and calls this until the job is done
  or the attempt limit is reached.
* ``mark_failed``: store the reason on the document so it shows up for a person.
"""
from __future__ import annotations

import os

from db import documents_repo
from db.runtime import data_api_from_env

_db = None
_bda = None
DONE_OK = "Success"
DONE_BAD = ("ServiceError", "ClientError")


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def bda():
    global _bda
    if _bda is None:
        import boto3
        _bda = boto3.client("bedrock-data-automation-runtime")
    return _bda


def start(event, _context=None):
    doc_id = int(event["documentId"])
    out_bucket = os.environ["OUTPUT_BUCKET"]
    resp = bda().invoke_data_automation_async(
        clientToken=f"truemargin-doc-{doc_id}-v1",
        inputConfiguration={"s3Uri": f"s3://{event['bucket']}/{event['key']}"},
        outputConfiguration={"s3Uri": f"s3://{out_bucket}/bda-output/{doc_id}/"},
        dataAutomationConfiguration={"dataAutomationProjectArn": os.environ["PROJECT_ARN"], "stage": "LIVE"},
        dataAutomationProfileArn=os.environ["PROFILE_ARN"],
    )
    documents_repo.mark(database(), doc_id, "extracting", invocation_arn=resp["invocationArn"])
    return {"invocationArn": resp["invocationArn"], "attempts": 0, "status": "Created"}


def check(event, _context=None):
    resp = bda().get_data_automation_status(invocationArn=event["invocationArn"])
    status = resp["status"]
    return {
        "invocationArn": event["invocationArn"],
        "attempts": int(event.get("attempts", 0)) + 1,
        "status": status,
        "outputUri": (resp.get("outputConfiguration") or {}).get("s3Uri"),
        "error": " ".join(x for x in (resp.get("errorType"), resp.get("errorMessage")) if x) or None,
    }


def mark_failed(event, _context=None):
    job = event.get("job") or {}
    caught = event.get("caught") or {}
    reason = (caught.get("Error") and f"{caught['Error']}: {caught.get('Cause', '')[:500]}") or job.get("error") or (f"extraction still {job.get('status')} after {job.get('attempts')} checks"
                                  if job.get("status") not in DONE_BAD else job.get("status"))
    documents_repo.mark(database(), int(event["documentId"]), "failed", error=reason)
    return {"documentId": int(event["documentId"]), "status": "failed", "error": reason}
