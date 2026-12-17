"""Day 15 infrastructure: the nightly stock reconciliation schedule, its dead-letter queue,
and the two read-only inventory routes."""
import json

from tests.infra.test_documents import app_template
from tests.infra.test_packing import DATA_API
from tests.infra.test_receiving import _fn_id, _logical_id, _statements, _tpl
from tests.infra.test_stacks import _role_actions, resources
from truemargin_stack.receiving import (
    SECRET_NAME,
    STOCK_LOCATIONS,
    STOCK_RECON_SCHEDULE,
)

NAMES = ("truemargin-stock-recon", "truemargin-stock-recon-api")
ROUTES = ["GET /inventory/reconciliation/{date}", "GET /inventory/{sku}/reorder"]


def _schedule():
    (s,) = [s for s in resources(app_template(), "AWS::Scheduler::Schedule") if s["Name"] == STOCK_RECON_SCHEDULE]
    return s


def _dlq():
    return _logical_id("AWS::SQS::Queue", lambda p: p.get("QueueName") == "truemargin-stock-recon-dlq")


def _fns():
    return {f["FunctionName"]: f for f in resources(app_template(), "AWS::Lambda::Function")
            if f.get("FunctionName") in NAMES}


def test_the_reconciliation_runs_at_half_past_eleven_new_york_time_with_retries_and_a_dlq():
    s = _schedule()
    assert s["State"] == "ENABLED" and s["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert s["ScheduleExpression"] == "cron(30 23 * * ? *)"
    assert s["ScheduleExpressionTimezone"] == "America/New_York"     # stays at 23:30 through daylight saving
    t = s["Target"]
    assert t["Arn"] == {"Fn::GetAtt": [_fn_id("truemargin-stock-recon"), "Arn"]}
    assert t["RetryPolicy"] == {"MaximumEventAgeInSeconds": 7200, "MaximumRetryAttempts": 2}
    assert t["DeadLetterConfig"] == {"Arn": {"Fn::GetAtt": [_dlq(), "Arn"]}}
    assert json.loads(t["Input"]) == {"source": "schedule"}


def test_the_schedule_role_invokes_the_recon_and_writes_the_dlq_and_nothing_else():
    role = _schedule()["Target"]["RoleArn"]["Fn::GetAtt"][0]
    trust = _tpl()["Resources"][role]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust == [{"Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": "scheduler.amazonaws.com"},
                      "Condition": {"StringEquals": {
                          "aws:SourceAccount": "111122223333",
                          "aws:SourceArn": "arn:aws:scheduler:us-east-1:111122223333:schedule/default/truemargin-stock-recon"}}}]
    sts = _statements(role)
    assert sorted(st["Action"] for st in sts) == ["lambda:InvokeFunction", "sqs:SendMessage"]
    fn = _fn_id("truemargin-stock-recon")
    invoke = next(st for st in sts if st["Action"] == "lambda:InvokeFunction")
    assert invoke["Resource"] == [{"Fn::GetAtt": [fn, "Arn"]}, {"Fn::Join": ["", [{"Fn::GetAtt": [fn, "Arn"]}, ":*"]]}]
    send = next(st for st in sts if st["Action"] == "sqs:SendMessage")
    assert send["Resource"] == {"Fn::GetAtt": [_dlq(), "Arn"]}


def test_the_dead_letter_queue_is_encrypted_and_tls_only():
    tpl = _tpl()
    q = tpl["Resources"][_dlq()]["Properties"]
    assert q["SqsManagedSseEnabled"] is True and q["MessageRetentionPeriod"] == 14 * 24 * 3600
    (policy,) = [r["Properties"] for r in tpl["Resources"].values() if r["Type"] == "AWS::SQS::QueuePolicy"
                 and {"Ref": _dlq()} in r["Properties"]["Queues"]]
    deny = [s for s in policy["PolicyDocument"]["Statement"] if s["Effect"] == "Deny"]
    assert deny and deny[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_the_recon_lambda_reads_the_database_and_the_cin7_secret_only():
    assert _role_actions(app_template(), "truemargin-stock-recon") == DATA_API
    secret = _logical_id("AWS::SecretsManager::Secret", lambda p: p.get("Name") == SECRET_NAME)
    role = _tpl()["Resources"][_fn_id("truemargin-stock-recon")]["Properties"]["Role"]["Fn::GetAtt"][0]
    sts = _statements(role)
    assert {"Ref": secret} in [st["Resource"] for st in sts]
    for st in sts:
        assert st["Resource"] != "*" and "*" not in st["Action"]


def test_the_api_lambda_reads_the_database_only():
    assert _role_actions(app_template(), "truemargin-stock-recon-api") == DATA_API
    secret = _logical_id("AWS::SecretsManager::Secret", lambda p: p.get("Name") == SECRET_NAME)
    role = _tpl()["Resources"][_fn_id("truemargin-stock-recon-api")]["Properties"]["Role"]["Fn::GetAtt"][0]
    assert {"Ref": secret} not in [st["Resource"] for st in _statements(role)]


def test_one_bundle_two_entry_points_timeouts_and_environment():
    fns = _fns()
    assert fns["truemargin-stock-recon"]["Handler"] == "handler.nightly"
    assert fns["truemargin-stock-recon-api"]["Handler"] == "handler.api"
    assert fns["truemargin-stock-recon"]["Timeout"] == 300
    assert fns["truemargin-stock-recon-api"]["Timeout"] == 30
    for name in NAMES:
        assert fns[name]["Architectures"] == ["arm64"] and "VpcConfig" not in fns[name]
        assert fns[name]["Runtime"] == "python3.13"
    env = fns["truemargin-stock-recon"]["Environment"]["Variables"]
    assert set(env) == {"CLUSTER_ARN", "SECRET_ARN", "DB_NAME", "CIN7_SECRET_ARN", "STOCK_LOCATIONS"}
    assert json.loads(env["STOCK_LOCATIONS"]) == STOCK_LOCATIONS
    assert set(fns["truemargin-stock-recon-api"]["Environment"]["Variables"]) == {"CLUSTER_ARN", "SECRET_ARN", "DB_NAME"}


def test_the_two_routes_are_read_only_and_behind_iam():
    routes = [r for r in resources(app_template(), "AWS::ApiGatewayV2::Route") if r["RouteKey"] in ROUTES]
    assert sorted(r["RouteKey"] for r in routes) == sorted(ROUTES)
    assert all(r["AuthorizationType"] == "AWS_IAM" for r in routes)


def test_only_the_schedule_role_can_start_a_reconciliation():
    perms = [p for p in resources(app_template(), "AWS::Lambda::Permission")
             if p["FunctionName"] == {"Fn::GetAtt": [_fn_id("truemargin-stock-recon"), "Arn"]}]
    assert perms == []          # no resource policy: the scheduler assumes its own role, nothing else invokes it


def test_stock_lambdas_wait_for_the_migrations():
    tpl = _tpl()
    schema = next(lid for lid, r in tpl["Resources"].items() if r["Type"] == "AWS::CloudFormation::CustomResource")
    for name in NAMES:
        assert schema in tpl["Resources"][_fn_id(name)].get("DependsOn", [])
