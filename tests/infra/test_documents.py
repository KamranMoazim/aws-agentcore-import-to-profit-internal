"""Day 2 infrastructure: BDA blueprint and project, the document workflow, its trigger, SES."""
from functools import lru_cache

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from tests.infra.test_stacks import _role_actions, resources
from tests.support import asl
from truemargin import bda
from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack
from truemargin_stack.documents import MAX_POLLS


@lru_cache(maxsize=2)
def app_stack(domain: str | None = None) -> AppStack:
    app = cdk.App(context={"inbox_domain": domain} if domain else {})
    env = cdk.Environment(account="111122223333", region="us-east-1")
    data = DataStack(app, "TrueMarginData", env=env)
    return AppStack(app, "TrueMarginApp", data=data, env=env)


@lru_cache(maxsize=2)
def app_template(domain: str | None = None) -> Template:
    return Template.from_stack(app_stack(domain))


@lru_cache(maxsize=1)
def definition() -> dict:
    return asl.definition_from_template(app_template().to_json())


def test_blueprint_is_the_file_in_the_repo():
    app_template().has_resource_properties("AWS::Bedrock::Blueprint", {
        "BlueprintName": "truemargin-commercial-invoice", "Type": "DOCUMENT",
        "Schema": bda.load_blueprint("commercial_invoice")})


def test_entry_summary_blueprint_is_the_file_in_the_repo():
    app_template().has_resource_properties("AWS::Bedrock::Blueprint", {
        "BlueprintName": "truemargin-entry-summary", "Type": "DOCUMENT",
        "Schema": bda.load_blueprint("entry_summary")})


def test_project_uses_the_blueprints_and_keeps_bounding_boxes():
    app_template().has_resource_properties("AWS::Bedrock::DataAutomationProject", {
        "ProjectName": "truemargin-documents",
        "CustomOutputConfiguration": {"Blueprints": [Match.object_like({"BlueprintStage": "LIVE"})] * 4},
        "StandardOutputConfiguration": {"Document": Match.object_like({
            "Extraction": {"Granularity": {"Types": ["PAGE", "ELEMENT"]}, "BoundingBox": {"State": "ENABLED"}}})},
    })


def test_workflow_definition_is_valid_asl():
    assert asl.validate(definition()) == []


def test_validator_catches_what_cdk_let_through_once():
    bad = {"StartAt": "A", "States": {"A": {"Type": "Task", "Resource": "x", "Parameters": "$.job", "End": True}}}
    assert asl.validate(bad) == ["A: Parameters must be an object, got str"]


def event(key="mail/abc"):
    return {"detail": {"bucket": {"name": "inbox"}, "object": {"key": key, "size": 100}}}


def stubs(statuses=("InProgress", "Success"), normalize=None, intake_docs=None):
    seen = {"check_inputs": [], "failed": []}
    queue = list(statuses)
    docs = intake_docs if intake_docs is not None else [
        {"documentId": 7, "duplicate": False, "bucket": "inbox", "key": "documents/ab/ab.pdf"}]

    def check(job):
        seen["check_inputs"].append(job)
        status = queue.pop(0) if queue else statuses[-1]
        return {**job, "attempts": job["attempts"] + 1, "status": status, "outputUri": "s3://inbox/bda-output/7/m.json"}

    def failed(item):
        seen["failed"].append(item)
        return {"documentId": item["documentId"], "status": "failed"}

    return seen, {
        "Intake": lambda e: {"documents": docs, "skipped": []},
        "StartExtraction": lambda item: {"invocationArn": "arn:inv/1", "attempts": 0, "status": "Created"},
        "CheckExtraction": check,
        "Normalize": normalize or (lambda item: {"documentId": item["documentId"], "status": "extracted", "checks": []}),
        "MarkFailed": failed,
        "MatchItems": lambda e: {"documents": {}, "totals": {"exact": 0, "suggested": 0, "unknown": 0, "usable": 0}},
        "CrossCheck": lambda e: {"pos": {}, "shipments": {}},
        "RaiseFlags": lambda e: {"raised": [], "open": 0, "cleared": []},
    }


def test_new_invoice_is_extracted_then_normalized():
    seen, tasks = stubs()
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert out["results"] == [{"documentId": 7, "status": "extracted", "checks": []}]
    assert trace == ["Intake", "EachDocument", "AlreadySeen?", "StartExtraction", "WaitForBda", "CheckExtraction",
                     "ExtractionDone?", "WaitForBda", "CheckExtraction", "ExtractionDone?", "Normalize", "MatchItems",
                     "CrossCheck", "RaiseFlags", "Done"]
    # The poll step gets only the job, not the whole item.
    assert set(seen["check_inputs"][0]) == {"invocationArn", "attempts", "status"}


def test_the_same_file_twice_is_not_paid_for_twice():
    _, tasks = stubs(intake_docs=[{"documentId": 7, "duplicate": True, "bucket": "inbox", "key": "k"}])
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert "StartExtraction" not in trace
    assert out["results"] == [{"documentId": 7, "status": "duplicate", "checks": []}]


@pytest.mark.parametrize("status", ["ClientError", "ServiceError"])
def test_bda_errors_mark_the_document_failed(status):
    seen, tasks = stubs(statuses=(status,))
    asl.run(definition(), event(), tasks)
    assert len(seen["failed"]) == 1 and seen["failed"][0]["job"]["status"] == status


def test_a_job_that_never_finishes_stops_after_the_limit():
    seen, tasks = stubs(statuses=("InProgress",))
    trace = []
    asl.run(definition(), event(), tasks, trace=trace, max_steps=2000)
    assert trace.count("CheckExtraction") == MAX_POLLS
    assert seen["failed"][0]["job"]["attempts"] == MAX_POLLS


def test_a_crash_in_normalize_is_caught_per_document():
    def boom(item):
        raise asl.TaskFailed("DatabaseError", "check constraint")
    seen, tasks = stubs(normalize=boom, intake_docs=[
        {"documentId": 7, "duplicate": False, "bucket": "inbox", "key": "a"},
        {"documentId": 8, "duplicate": True, "bucket": "inbox", "key": "b"}])
    out = asl.run(definition(), event(), tasks)
    assert seen["failed"][0]["caught"] == {"Error": "DatabaseError", "Cause": "check constraint"}
    assert [r["status"] for r in out["results"]] == ["failed", "duplicate"]


def test_rule_starts_the_workflow_only_for_mail_and_uploads():
    rule = resources(app_template(), "AWS::Events::Rule")[0]
    pattern = rule["EventPattern"]
    assert pattern["source"] == ["aws.s3"] and pattern["detail-type"] == ["Object Created"]
    assert pattern["detail"]["object"]["key"] == [{"prefix": "mail/"}, {"prefix": "uploads/"}]
    assert rule["Targets"][0]["Arn"]["Ref"].startswith("DocumentsWorkflow")


def test_workflow_is_traced_and_has_a_timeout():
    sm = resources(app_template(), "AWS::StepFunctions::StateMachine")[0]
    assert sm["TracingConfiguration"] == {"Enabled": True}
    assert definition().get("TimeoutSeconds") == 3600


def test_extraction_roles_hold_only_their_step():
    app = app_template()
    start = _role_actions(app, "truemargin-doc-extract-start")
    check = _role_actions(app, "truemargin-doc-extract-check")
    assert "bedrock:InvokeDataAutomationAsync" in start and "bedrock:GetDataAutomationStatus" not in start
    assert "bedrock:GetDataAutomationStatus" in check
    assert not any(a.startswith(("rds-data:", "s3:", "secretsmanager:")) for a in check)
    normalize = _role_actions(app, "truemargin-doc-normalize")
    assert not any(a.startswith("bedrock:") for a in normalize)


def test_no_ses_without_a_domain():
    app_template().resource_count_is("AWS::SES::ReceiptRule", 0)


def test_ses_scans_requires_tls_and_writes_to_mail_prefix():
    tpl = app_template("docs.oakline.example")
    tpl.has_resource_properties("AWS::SES::ReceiptRule", {"Rule": Match.object_like({
        "Recipients": ["invoices@docs.oakline.example"], "ScanEnabled": True, "TlsPolicy": "Require",
        "Actions": [{"S3Action": Match.object_like({"ObjectKeyPrefix": "mail/"})}]})})
