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


def test_posting_rule_sends_every_rule_type_to_the_queue():
    from truemargin import posting
    _, app = templates()
    rules = [r for r in resources(app, "AWS::Events::Rule") if r.get("Name") == "truemargin-posting"]
    assert len(rules) == 1
    pattern = rules[0]["EventPattern"]
    assert pattern["source"] == ["truemargin"]
    assert pattern["detail-type"] == sorted(posting.RULES)
    assert "EventBusName" not in rules[0]          # the default bus


def test_posting_queue_has_a_dlq_and_outlasts_the_lambda():
    _, app = templates()
    queues = {q["QueueName"]: q for q in resources(app, "AWS::SQS::Queue")
              if q.get("QueueName", "").startswith("truemargin-posting")}
    main = queues["truemargin-posting"]
    assert main["RedrivePolicy"]["maxReceiveCount"] == 20
    assert main["VisibilityTimeout"] >= 6 * 30
    assert main["SqsManagedSseEnabled"] and queues["truemargin-posting-dlq"]["SqsManagedSseEnabled"]
    maps = resources(app, "AWS::Lambda::EventSourceMapping")
    m = next(m for m in maps if m.get("BatchSize") == 1 and "ReportBatchItemFailures" in m.get("FunctionResponseTypes", []))
    assert m


def test_posting_lambda_reads_the_queue_and_the_data_api_only():
    _, app = templates()
    acts = _role_actions(app, "truemargin-posting")
    assert {a for a in acts if not a.startswith(("rds-data:", "secretsmanager:", "kms:"))} == {
        "sqs:ReceiveMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl", "sqs:DeleteMessage",
        "sqs:GetQueueAttributes"}
