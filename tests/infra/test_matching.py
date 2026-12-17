"""Day 12 infrastructure: the receipt event, the rule that starts the match, and the match routes."""
from tests.infra.test_documents import app_template
from tests.infra.test_packing import DATA_API
from tests.infra.test_receiving import _fn_id, _logical_id, _statements, _tpl
from tests.infra.test_stacks import _role_actions, resources
from truemargin_stack.receiving import RECEIPT_DETAIL_TYPE, RECEIPT_SOURCE

DEFAULT_BUS = "arn:aws:events:us-east-1:111122223333:event-bus/default"


def _fns():
    return {f["FunctionName"]: f for f in resources(app_template(), "AWS::Lambda::Function")
            if f.get("FunctionName", "").startswith("truemargin-")}


def _rule():
    (rule,) = [r for r in resources(app_template(), "AWS::Events::Rule") if r.get("Name") == "truemargin-receipt-stored"]
    return rule


def test_the_poll_may_put_receipt_events_on_the_default_bus_and_nothing_else():
    role = _tpl()["Resources"][_fn_id("truemargin-cin7-poll")]["Properties"]["Role"]["Fn::GetAtt"][0]
    puts = [st for st in _statements(role) if st["Action"] == "events:PutEvents"]
    assert puts == [{"Action": "events:PutEvents", "Effect": "Allow", "Resource": DEFAULT_BUS,
                     "Condition": {"StringEquals": {"events:source": RECEIPT_SOURCE}}}]
    env = _fns()["truemargin-cin7-poll"]["Environment"]["Variables"]
    assert env["EVENT_BUS_NAME"] == "default"


def test_the_rule_sends_only_receipt_events_to_the_match_lambda():
    rule = _rule()
    assert rule["State"] == "ENABLED" and "EventBusName" not in rule        # the default bus
    assert rule["EventPattern"] == {"source": [RECEIPT_SOURCE], "detail-type": [RECEIPT_DETAIL_TYPE]}
    (target,) = rule["Targets"]
    assert target["Arn"] == {"Fn::GetAtt": [_fn_id("truemargin-match-on-receipt"), "Arn"]}
    assert target["RetryPolicy"] == {"MaximumEventAgeInSeconds": 3600, "MaximumRetryAttempts": 2}
    dlq = _logical_id("AWS::SQS::Queue", lambda p: p.get("QueueName") == "truemargin-match-dlq")
    assert target["DeadLetterConfig"] == {"Arn": {"Fn::GetAtt": [dlq, "Arn"]}}


def test_only_that_rule_may_invoke_the_match_lambda():
    perms = [p for p in resources(app_template(), "AWS::Lambda::Permission")
             if p["FunctionName"] == {"Fn::GetAtt": [_fn_id("truemargin-match-on-receipt"), "Arn"]}]
    assert len(perms) == 1 and perms[0]["Principal"] == "events.amazonaws.com"
    rule = _logical_id("AWS::Events::Rule", lambda p: p.get("Name") == "truemargin-receipt-stored")
    assert perms[0]["SourceArn"] == {"Fn::GetAtt": [rule, "Arn"]}


def test_the_dead_letter_queue_is_encrypted_tls_only_and_writable_only_by_the_rule():
    tpl = _tpl()
    dlq = _logical_id("AWS::SQS::Queue", lambda p: p.get("QueueName") == "truemargin-match-dlq")
    q = tpl["Resources"][dlq]["Properties"]
    assert q["SqsManagedSseEnabled"] is True and q["MessageRetentionPeriod"] == 14 * 24 * 3600
    (policy,) = [r["Properties"] for r in tpl["Resources"].values() if r["Type"] == "AWS::SQS::QueuePolicy"
                 and {"Ref": dlq} in r["Properties"]["Queues"]]
    sts = policy["PolicyDocument"]["Statement"]
    deny = [s for s in sts if s["Effect"] == "Deny"]
    assert deny and deny[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    allow = [s for s in sts if s["Effect"] == "Allow"]
    assert [s["Principal"] for s in allow] == [{"Service": "events.amazonaws.com"}]
    assert allow[0]["Action"] == "sqs:SendMessage"
    rule = _logical_id("AWS::Events::Rule", lambda p: p.get("Name") == "truemargin-receipt-stored")
    assert allow[0]["Condition"] == {"ArnEquals": {"aws:SourceArn": {"Fn::GetAtt": [rule, "Arn"]}}}


def test_match_lambdas_use_the_database_and_nothing_else():
    # day 13: a match may also start the debit note workflow and put the shipment's Goods Received
    for name in ("truemargin-match-on-receipt", "truemargin-match-api"):
        assert _role_actions(app_template(), name) == DATA_API | {"states:StartExecution", "events:PutEvents"}


def test_one_bundle_two_entry_points_timeouts_and_architecture():
    fns = _fns()
    assert fns["truemargin-match-on-receipt"]["Handler"] == "handler.on_receipt"
    assert fns["truemargin-match-api"]["Handler"] == "handler.api"
    assert fns["truemargin-match-on-receipt"]["Timeout"] == 60
    assert fns["truemargin-match-api"]["Timeout"] == 30
    for name in ("truemargin-match-on-receipt", "truemargin-match-api"):
        assert fns[name]["Architectures"] == ["arm64"] and "VpcConfig" not in fns[name]
        assert fns[name]["Runtime"] == "python3.13"


def test_match_routes_are_behind_iam():
    routes = [r for r in resources(app_template(), "AWS::ApiGatewayV2::Route")
              if r["RouteKey"] in ("GET /matches/{poNumber}", "POST /matches/{poNumber}")]
    assert len(routes) == 2 and all(r["AuthorizationType"] == "AWS_IAM" for r in routes)


def test_match_lambdas_wait_for_the_migrations():
    tpl = _tpl()
    schema = next(lid for lid, r in tpl["Resources"].items() if r["Type"] == "AWS::CloudFormation::CustomResource")
    for name in ("truemargin-match-on-receipt", "truemargin-match-api"):
        assert schema in tpl["Resources"][_fn_id(name)].get("DependsOn", [])
