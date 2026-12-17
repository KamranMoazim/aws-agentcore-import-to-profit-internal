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


def _schedules():
    from tests.infra.test_documents import app_template
    return {s["Name"]: s for s in resources(app_template(), "AWS::Scheduler::Schedule")}


def test_fx_schedules_fetch_rates_on_weekdays_and_revalue_on_the_first():
    s = _schedules()
    rates, reval = s["truemargin-fx-rates"], s["truemargin-fx-revalue"]
    assert rates["ScheduleExpression"] == "cron(0 17 ? * MON-FRI *)"
    assert rates["ScheduleExpressionTimezone"] == "Etc/UTC"
    assert reval["ScheduleExpression"] == "cron(0 6 1 * ? *)"
    assert reval["ScheduleExpressionTimezone"] == "America/New_York"
    for sch in (rates, reval):
        assert sch["State"] == "ENABLED"
        assert sch["Target"]["RetryPolicy"] == {"MaximumEventAgeInSeconds": 7200, "MaximumRetryAttempts": 2}


def test_each_fx_schedule_role_invokes_its_own_lambda_only():
    from tests.infra.test_documents import app_template
    tpl = app_template().to_json()["Resources"]
    fns = {r["Properties"].get("FunctionName"): lid for lid, r in tpl.items() if r["Type"] == "AWS::Lambda::Function"}
    for name, sch in _schedules().items():
        if not name.startswith("truemargin-fx-"):
            continue
        assert sch["Target"]["Arn"] == {"Fn::GetAtt": [fns[name], "Arn"]}
        role = sch["Target"]["RoleArn"]["Fn::GetAtt"][0]
        trust = tpl[role]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
        assert trust["Condition"]["StringEquals"]["aws:SourceArn"].endswith(f":schedule/default/{name}")
        sts = [st for r in tpl.values() if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
               for st in r["Properties"]["PolicyDocument"]["Statement"]]
        assert [st["Action"] for st in sts] == ["lambda:InvokeFunction"]
        assert sts[0]["Resource"][0] == {"Fn::GetAtt": [fns[name], "Arn"]}


def test_fx_lambdas_use_the_data_api_only():
    _, app = templates()
    for name in ("truemargin-fx-rates", "truemargin-fx-revalue"):
        acts = _role_actions(app, name)
        assert acts and all(a.startswith(("rds-data:", "secretsmanager:", "kms:", "logs:")) for a in acts), acts


# ---- day 19: Shopify sales

def _shopify_template(source="aws.partner/shopify.com/7654321/truemargin-dev", accept=None):
    import aws_cdk as cdk
    from aws_cdk.assertions import Template

    from truemargin_stack.app_stack import AppStack
    from truemargin_stack.data_stack import DataStack
    ctx = {"shopify_event_source": source} if source else {}
    if accept is not None:
        ctx["shopify_accept_test_orders"] = accept
    app = cdk.App(context=ctx)
    env = cdk.Environment(account="111122223333", region="us-east-1")
    data = DataStack(app, "TrueMarginData", env=env)
    return Template.from_stack(AppStack(app, "TrueMarginApp", data=data, env=env))


def test_sales_rule_takes_receipts_and_bills_from_the_default_bus():
    _, app = templates()
    rule = next(r for r in resources(app, "AWS::Events::Rule") if r.get("Name") == "truemargin-sales")
    assert rule["EventPattern"] == {"source": ["truemargin"],
                                    "detail-type": ["Entry Summary Filed", "Freight Billed", "Goods Received"]}
    assert "EventBusName" not in rule


def test_without_a_shopify_source_there_is_no_partner_bus():
    _, app = templates()
    assert resources(app, "AWS::Events::EventBus") == []
    assert not [r for r in resources(app, "AWS::Events::Rule") if r.get("Name") == "truemargin-shopify-sales"]


def test_the_shopify_bus_is_named_after_the_partner_source_and_filters_topics():
    tpl = _shopify_template()
    bus = resources(tpl, "AWS::Events::EventBus")
    assert bus == [{"Name": "aws.partner/shopify.com/7654321/truemargin-dev",
                    "EventSourceName": "aws.partner/shopify.com/7654321/truemargin-dev"}]
    rule = next(r for r in resources(tpl, "AWS::Events::Rule") if r.get("Name") == "truemargin-shopify-sales")
    assert rule["EventPattern"] == {
        "source": [{"prefix": "aws.partner/shopify.com/"}], "detail-type": ["shopifyWebhook"],
        "detail": {"metadata": {"X-Shopify-Topic": ["orders/create", "refunds/create"]}}}
    assert len(rule["Targets"]) == 1


def test_only_the_shopify_rule_and_the_sales_rule_can_send_to_the_sales_queue():
    tpl = _shopify_template()
    pols = [p for p in resources(tpl, "AWS::SQS::QueuePolicy")
            if any("truemargin-shopify-sales" in str(st.get("Condition")) for st in p["PolicyDocument"]["Statement"])]
    assert len(pols) == 1
    st = next(s for s in pols[0]["PolicyDocument"]["Statement"] if "truemargin-shopify-sales" in str(s.get("Condition")))
    assert st["Action"] == "sqs:SendMessage" and st["Principal"] == {"Service": "events.amazonaws.com"}


def test_a_source_that_is_not_shopify_is_refused_at_synth():
    import pytest
    with pytest.raises(ValueError, match="aws.partner/shopify.com/"):
        _shopify_template("aws.partner/example.com/1/x")


def test_test_orders_are_off_unless_the_context_says_so():
    def env(tpl):
        fn = next(r for r in resources(tpl, "AWS::Lambda::Function") if r.get("FunctionName") == "truemargin-sales")
        return fn["Environment"]["Variables"]["ACCEPT_TEST_ORDERS"]
    assert env(_shopify_template(None)) == "false"
    assert env(_shopify_template(accept="true")) == "true"


def test_sales_lambda_reads_its_queue_and_the_data_api_only():
    _, app = templates()
    acts = _role_actions(app, "truemargin-sales")
    assert {a for a in acts if not a.startswith(("rds-data:", "secretsmanager:", "kms:"))} == {
        "sqs:ReceiveMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl", "sqs:DeleteMessage",
        "sqs:GetQueueAttributes"}
    queues = {q["QueueName"]: q for q in resources(app, "AWS::SQS::Queue")}
    assert queues["truemargin-sales"]["RedrivePolicy"]["maxReceiveCount"] == 20
    assert queues["truemargin-sales"]["VisibilityTimeout"] >= 180


# ---- Day 20: QuickBooks sync -------------------------------------------------------------

def _fn(app, name):
    return next(r for r in resources(app, "AWS::Lambda::Function") if r.get("FunctionName") == name)


def test_qbo_sync_runs_hourly_one_at_a_time():
    _, app = templates()
    sch = _schedules()["truemargin-qbo-sync"]
    assert sch["ScheduleExpression"] == "rate(1 hour)"
    assert sch["Target"]["RetryPolicy"] == {"MaximumEventAgeInSeconds": 7200, "MaximumRetryAttempts": 2}
    f = _fn(app, "truemargin-qbo-sync")
    assert f["ReservedConcurrentExecutions"] == 1       # one refresh of the rotating token at a time
    assert f["Timeout"] == 120
    assert "QBO_SECRET_ARN" in f["Environment"]["Variables"]


def test_qbo_secret_starts_unconfigured_and_names_every_field():
    import json
    _, app = templates()
    sec = next(s for s in resources(app, "AWS::SecretsManager::Secret") if s.get("Name") == "truemargin/quickbooks")
    raw = sec["SecretString"]
    text = raw if isinstance(raw, str) else "".join(p if isinstance(p, str) else "" for p in raw["Fn::Join"][1])
    d = json.loads(text)
    assert set(d) == {"client_id", "client_secret", "realm_id", "refresh_token", "environment"}
    assert d["environment"] == "sandbox" and d["refresh_token"] == "REPLACE_ME"


def test_qbo_sync_can_read_and_rotate_its_own_secret_and_nothing_more():
    _, app = templates()
    allowed = _role_actions(app, "truemargin-qbo-sync")
    assert {a for a in allowed if not a.startswith(("rds-data:", "kms:"))} == {
        "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "secretsmanager:PutSecretValue"}
    tpl = app.to_json()["Resources"]
    secret_id = next(lid for lid, r in tpl.items() if r["Type"] == "AWS::SecretsManager::Secret"
                     and r["Properties"].get("Name") == "truemargin/quickbooks")
    role = _fn(app, "truemargin-qbo-sync")["Role"]["Fn::GetAtt"][0]
    for r in tpl.values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]:
            for st in r["Properties"]["PolicyDocument"]["Statement"]:
                acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
                if "secretsmanager:PutSecretValue" in acts:
                    assert st["Resource"] == {"Ref": secret_id}
    assert not any(a.startswith(("sqs:", "events:", "s3:", "ses:", "lambda:")) for a in allowed)
