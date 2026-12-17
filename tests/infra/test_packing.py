"""Day 3 infrastructure: the packing list blueprint, the CrossCheck step, the shipment API."""
from aws_cdk.assertions import Match

from tests.infra.test_documents import app_template, definition, event, stubs
from tests.infra.test_stacks import _role_actions, resources
from tests.support import asl
from truemargin import bda

DATA_API = {"rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
            "rds-data:CommitTransaction", "rds-data:RollbackTransaction",
            "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "kms:Decrypt"}


def test_packing_list_blueprint_is_the_file_in_the_repo():
    app_template().has_resource_properties("AWS::Bedrock::Blueprint", {
        "BlueprintName": "truemargin-packing-list", "Type": "DOCUMENT",
        "Schema": bda.load_blueprint("packing_list")})
    app_template().resource_count_is("AWS::Bedrock::Blueprint", 4)  # + the entry summary (day 8), the forwarder's invoice (day 9)


def test_one_project_holds_every_blueprint():
    project = resources(app_template(), "AWS::Bedrock::DataAutomationProject")
    assert len(project) == 1
    arns = [b["BlueprintArn"]["Fn::GetAtt"][0] for b in project[0]["CustomOutputConfiguration"]["Blueprints"]]
    assert [a.split("Blueprint")[0] for a in arns] == ["DocumentsInvoice", "DocumentsPackingList", "DocumentsEntrySummary",
                                                       "DocumentsForwarderInvoice"]


def test_crosscheck_and_shipment_api_can_reach_the_database_and_nothing_else():
    app = app_template()
    assert _role_actions(app, "truemargin-doc-crosscheck") == DATA_API
    assert _role_actions(app, "truemargin-shipment-api") == DATA_API


def test_new_functions_have_short_timeouts():
    fns = {f["FunctionName"]: f for f in resources(app_template(), "AWS::Lambda::Function")
           if f.get("FunctionName", "").startswith("truemargin-")}
    assert fns["truemargin-doc-crosscheck"]["Timeout"] == 60
    assert fns["truemargin-shipment-api"]["Timeout"] == 30
    assert fns["truemargin-shipment-api"]["Architectures"] == ["arm64"]


def test_shipment_routes_need_iam_auth():
    app_template().has_resource_properties("AWS::ApiGatewayV2::Route", {
        "RouteKey": "GET /shipments/{shipmentRef}", "AuthorizationType": "AWS_IAM"})
    app_template().has_resource_properties("AWS::ApiGatewayV2::Route", {
        "RouteKey": "POST /shipments", "AuthorizationType": "AWS_IAM", "Target": Match.any_value()})


def test_crosscheck_state_is_valid_and_gets_only_the_results():
    st = definition()["States"]["CrossCheck"]
    assert st["Parameters"] == {"documents.$": "$.results"}
    assert st["ResultPath"] == "$.crossCheck" and st["Next"] == "RaiseFlags"     # day 5
    assert st["Catch"] == [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.crossCheckError",
                            "Next": "CrossCheckFailed"}]
    assert asl.validate(definition()) == []


def test_crosscheck_runs_once_after_every_document_with_their_summaries():
    seen = []

    def cross(e):
        seen.append(e)
        return {"pos": {"PO-1042": ["invoiced_vs_packed"]}, "shipments": {}}
    _, tasks = stubs(intake_docs=[
        {"documentId": 7, "duplicate": False, "bucket": "inbox", "key": "a"},
        {"documentId": 8, "duplicate": False, "bucket": "inbox", "key": "b"}])
    tasks["CrossCheck"] = cross
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert trace.count("CrossCheck") == 1 and trace.index("CrossCheck") > max(
        i for i, s in enumerate(trace) if s == "Normalize")
    assert seen == [{"documents": [{"documentId": 7, "status": "extracted", "checks": []},
                                   {"documentId": 8, "status": "extracted", "checks": []}]}]
    assert out["crossCheck"]["pos"] == {"PO-1042": ["invoiced_vs_packed"]}


def test_a_failed_crosscheck_leaves_the_documents_stored_and_the_run_green():
    def boom(e):
        raise asl.TaskFailed("DatabaseResumingException", "cluster waking up")
    _, tasks = stubs()
    tasks["CrossCheck"] = boom
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert trace[-4:] == ["CrossCheck", "CrossCheckFailed", "RaiseFlags", "Done"]
    assert out["crossCheckError"]["Error"] == "DatabaseResumingException"
    assert out["results"][0]["status"] == "extracted"


def test_a_file_seen_before_still_passes_through_crosscheck():
    _, tasks = stubs(intake_docs=[{"documentId": 7, "duplicate": True, "bucket": "inbox", "key": "k"}])
    seen = []
    tasks["CrossCheck"] = lambda e: seen.append(e) or {"pos": {}, "shipments": {}}
    asl.run(definition(), event(), tasks)
    assert seen == [{"documents": [{"documentId": 7, "status": "duplicate", "checks": []}]}]
