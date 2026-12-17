"""Day 14 infrastructure: the valuation Lambda, its two rules with retries and a dead-letter
queue, and GET /inventory/{sku}/cost."""
from tests.infra.test_documents import app_template
from tests.infra.test_packing import DATA_API
from tests.infra.test_receiving import _fn_id, _logical_id, _tpl
from tests.infra.test_stacks import _role_actions, resources
from truemargin_stack.receiving import COST_BILLS, LEDGER_SOURCE, RECEIPT_DETAIL_TYPE, RECEIPT_SOURCE

NAMES = ("truemargin-wac", "truemargin-wac-api")
RULES = {"truemargin-wac-receipt": {"source": [RECEIPT_SOURCE], "detail-type": [RECEIPT_DETAIL_TYPE]},
         "truemargin-wac-true-up": {"source": [LEDGER_SOURCE], "detail-type": ["Freight Billed", "Entry Summary Filed"]}}


def _fns():
    return {f["FunctionName"]: f for f in resources(app_template(), "AWS::Lambda::Function")
            if f.get("FunctionName", "").startswith("truemargin-")}


def _dlq():
    return _logical_id("AWS::SQS::Queue", lambda p: p.get("QueueName") == "truemargin-wac-dlq")


def test_two_rules_send_receipts_and_cost_bills_to_the_wac_lambda():
    assert COST_BILLS == ["Freight Billed", "Entry Summary Filed"]
    rules = {r["Name"]: r for r in resources(app_template(), "AWS::Events::Rule") if r.get("Name") in RULES}
    assert set(rules) == set(RULES)
    for name, pattern in RULES.items():
        rule = rules[name]
        assert rule["State"] == "ENABLED" and "EventBusName" not in rule
        assert rule["EventPattern"] == pattern
        (target,) = rule["Targets"]
        assert target["Arn"] == {"Fn::GetAtt": [_fn_id("truemargin-wac"), "Arn"]}
        assert target["RetryPolicy"] == {"MaximumEventAgeInSeconds": 3600, "MaximumRetryAttempts": 2}
        assert target["DeadLetterConfig"] == {"Arn": {"Fn::GetAtt": [_dlq(), "Arn"]}}


def test_the_match_rule_is_untouched():
    (rule,) = [r for r in resources(app_template(), "AWS::Events::Rule") if r.get("Name") == "truemargin-receipt-stored"]
    (target,) = rule["Targets"]
    assert target["Arn"] == {"Fn::GetAtt": [_fn_id("truemargin-match-on-receipt"), "Arn"]}


def test_only_those_rules_may_invoke_the_wac_lambda():
    perms = [p for p in resources(app_template(), "AWS::Lambda::Permission")
             if p["FunctionName"] == {"Fn::GetAtt": [_fn_id("truemargin-wac"), "Arn"]}]
    assert {p["Principal"] for p in perms} == {"events.amazonaws.com"}
    rules = {_logical_id("AWS::Events::Rule", lambda p, n=n: p.get("Name") == n) for n in RULES}
    assert {p["SourceArn"]["Fn::GetAtt"][0] for p in perms} == rules


def test_the_dead_letter_queue_is_encrypted_tls_only_and_writable_only_by_the_rules():
    tpl = _tpl()
    q = tpl["Resources"][_dlq()]["Properties"]
    assert q["SqsManagedSseEnabled"] is True and q["MessageRetentionPeriod"] == 14 * 24 * 3600
    (policy,) = [r["Properties"] for r in tpl["Resources"].values() if r["Type"] == "AWS::SQS::QueuePolicy"
                 and {"Ref": _dlq()} in r["Properties"]["Queues"]]
    sts = policy["PolicyDocument"]["Statement"]
    deny = [s for s in sts if s["Effect"] == "Deny"]
    assert deny and deny[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    allow = [s for s in sts if s["Effect"] == "Allow"]
    assert {s["Principal"]["Service"] for s in allow} == {"events.amazonaws.com"}
    assert {s["Action"] for s in allow} == {"sqs:SendMessage"}
    rules = {_logical_id("AWS::Events::Rule", lambda p, n=n: p.get("Name") == n) for n in RULES}
    assert {s["Condition"]["ArnEquals"]["aws:SourceArn"]["Fn::GetAtt"][0] for s in allow} == rules


def test_wac_lambdas_use_the_database_and_nothing_else():
    for name in NAMES:
        assert _role_actions(app_template(), name) == DATA_API


def test_one_bundle_two_entry_points_timeouts_and_architecture():
    fns = _fns()
    assert fns["truemargin-wac"]["Handler"] == "handler.on_event"
    assert fns["truemargin-wac-api"]["Handler"] == "handler.api"
    assert fns["truemargin-wac"]["Timeout"] == 60
    assert fns["truemargin-wac-api"]["Timeout"] == 30
    for name in NAMES:
        assert fns[name]["Architectures"] == ["arm64"] and "VpcConfig" not in fns[name]
        assert fns[name]["Runtime"] == "python3.13"
        assert set(fns[name]["Environment"]["Variables"]) == {"CLUSTER_ARN", "SECRET_ARN", "DB_NAME"}


def test_the_cost_route_is_read_only_and_behind_iam():
    routes = [r for r in resources(app_template(), "AWS::ApiGatewayV2::Route") if r["RouteKey"].endswith("/cost")
              and "/inventory/" in r["RouteKey"]]     # day 15 adds two more /inventory routes (test_stock_recon.py)
    assert [r["RouteKey"] for r in routes] == ["GET /inventory/{sku}/cost"]
    assert routes[0]["AuthorizationType"] == "AWS_IAM"


def test_wac_lambdas_wait_for_the_migrations():
    tpl = _tpl()
    schema = next(lid for lid, r in tpl["Resources"].items() if r["Type"] == "AWS::CloudFormation::CustomResource")
    for name in NAMES:
        assert schema in tpl["Resources"][_fn_id(name)].get("DependsOn", [])
