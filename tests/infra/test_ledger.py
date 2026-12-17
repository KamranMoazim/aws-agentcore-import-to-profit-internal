"""Day 16: the ledger API is one more Lambda on the IAM-authorized HTTP API."""
from tests.infra.test_stacks import _role_actions, resources, templates


def test_ledger_api_routes_and_least_privilege():
    _, app = templates()
    keys = {r["RouteKey"] for r in resources(app, "AWS::ApiGatewayV2::Route")}
    assert {"POST /journal-entries", "GET /journal-entries/{entryId}",
            "POST /journal-entries/{entryId}/reversals", "GET /trial-balance"} <= keys
    assert _role_actions(app, "truemargin-ledger-api") == {
        "rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
        "rds-data:CommitTransaction", "rds-data:RollbackTransaction",
        "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "kms:Decrypt",
    }


def test_no_route_can_change_or_delete_an_entry():
    _, app = templates()
    for r in resources(app, "AWS::ApiGatewayV2::Route"):
        if "journal-entries" in r["RouteKey"]:
            assert r["RouteKey"].split()[0] in {"GET", "POST"}
