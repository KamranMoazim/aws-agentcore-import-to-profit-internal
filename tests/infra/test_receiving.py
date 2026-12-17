"""Day 11 infrastructure: the Cin7 secret, the scheduled poll, and the receiving route."""
from tests.infra.test_documents import app_template
from tests.infra.test_packing import DATA_API
from tests.infra.test_stacks import _role_actions, resources
from truemargin_stack.receiving import POLL_MINUTES, SECRET_NAME


def _tpl():
    return app_template().to_json()


def _logical_id(kind, pred):
    return next(lid for lid, r in _tpl()["Resources"].items() if r["Type"] == kind and pred(r["Properties"]))


def _fn_id(name):
    return _logical_id("AWS::Lambda::Function", lambda p: p.get("FunctionName") == name)


def _statements(role_id):
    return [st for r in _tpl()["Resources"].values() if r["Type"] == "AWS::IAM::Policy"
            and {"Ref": role_id} in r["Properties"]["Roles"]
            for st in r["Properties"]["PolicyDocument"]["Statement"]]


def test_one_secret_with_a_placeholder_and_no_value_in_the_template():
    (secret,) = [s for s in resources(app_template(), "AWS::SecretsManager::Secret") if s.get("Name") == SECRET_NAME]
    assert "SecretString" not in secret
    assert secret["GenerateSecretString"] == {"ExcludePunctuation": True, "GenerateStringKey": "application_key",
                                              "SecretStringTemplate": '{"account_id": "REPLACE_ME"}'}


def test_poll_reads_only_its_secret_and_the_database():
    # plus one PutEvents, for day 12's "Receipt stored" event (tests/infra/test_matching.py)
    assert _role_actions(app_template(), "truemargin-cin7-poll") == DATA_API | {"events:PutEvents"}
    fn = _tpl()["Resources"][_fn_id("truemargin-cin7-poll")]
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    secret_id = _logical_id("AWS::SecretsManager::Secret", lambda p: p.get("Name") == SECRET_NAME)
    sm = [st for st in _statements(role) if "secretsmanager:GetSecretValue" in st["Action"]]
    assert {"Ref": secret_id} in [st["Resource"] for st in sm]
    for st in _statements(role):
        assert st["Resource"] != "*" and "*" not in st["Action"]


def test_the_key_is_not_in_the_lambda_environment():
    env = _tpl()["Resources"][_fn_id("truemargin-cin7-poll")]["Properties"]["Environment"]["Variables"]
    assert set(env) == {"CLUSTER_ARN", "SECRET_ARN", "DB_NAME", "CIN7_SECRET_ARN", "EVENT_BUS_NAME"}
    secret_id = _logical_id("AWS::SecretsManager::Secret", lambda p: p.get("Name") == SECRET_NAME)
    assert env["CIN7_SECRET_ARN"] == {"Ref": secret_id}


def test_scheduler_invokes_the_poll_every_30_minutes_with_retries():
    (s,) = [s for s in resources(app_template(), "AWS::Scheduler::Schedule") if s["Name"] == "truemargin-cin7-poll"]
    assert s["Name"] == "truemargin-cin7-poll" and s["State"] == "ENABLED"
    assert s["ScheduleExpression"] == f"rate({POLL_MINUTES} minutes)" and s["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert s["Target"]["Arn"] == {"Fn::GetAtt": [_fn_id("truemargin-cin7-poll"), "Arn"]}
    assert s["Target"]["RetryPolicy"] == {"MaximumEventAgeInSeconds": 1200, "MaximumRetryAttempts": 2}


def test_the_schedule_role_can_invoke_the_poll_and_nothing_else():
    (s,) = [s for s in resources(app_template(), "AWS::Scheduler::Schedule") if s["Name"] == "truemargin-cin7-poll"]
    role = s["Target"]["RoleArn"]["Fn::GetAtt"][0]
    trust = _tpl()["Resources"][role]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust == [{"Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": "scheduler.amazonaws.com"},
                      "Condition": {"StringEquals": {
                          "aws:SourceAccount": "111122223333",
                          "aws:SourceArn": "arn:aws:scheduler:us-east-1:111122223333:schedule/default/truemargin-cin7-poll"}}}]
    sts = _statements(role)
    assert [st["Action"] for st in sts] == ["lambda:InvokeFunction"]
    fn = _fn_id("truemargin-cin7-poll")
    assert sts[0]["Resource"] == [{"Fn::GetAtt": [fn, "Arn"]}, {"Fn::Join": ["", [{"Fn::GetAtt": [fn, "Arn"]}, ":*"]]}]


def test_poll_and_api_timeouts_and_architecture():
    fns = {f["FunctionName"]: f for f in resources(app_template(), "AWS::Lambda::Function")
           if f.get("FunctionName", "").startswith("truemargin-")}
    assert fns["truemargin-cin7-poll"]["Timeout"] == 300      # room for one 60 s wait on a 429, and more
    assert fns["truemargin-receiving-api"]["Timeout"] == 30
    for name in ("truemargin-cin7-poll", "truemargin-receiving-api"):
        assert fns[name]["Architectures"] == ["arm64"] and "VpcConfig" not in fns[name]


def test_receiving_api_reads_the_database_only_behind_iam():
    assert _role_actions(app_template(), "truemargin-receiving-api") == DATA_API
    routes = [r for r in resources(app_template(), "AWS::ApiGatewayV2::Route")
              if r["RouteKey"] == "GET /receiving/{shipmentRef}"]
    assert len(routes) == 1 and routes[0]["AuthorizationType"] == "AWS_IAM"


def test_poll_and_api_wait_for_the_migrations():
    tpl = _tpl()
    schema = next(lid for lid, r in tpl["Resources"].items() if r["Type"] == "AWS::CloudFormation::CustomResource")
    for name in ("truemargin-cin7-poll", "truemargin-receiving-api"):
        assert schema in tpl["Resources"][_fn_id(name)].get("DependsOn", [])


def test_lambda_bundles_carry_the_integrations_package():
    from truemargin_stack import bundle
    assert "integrations" in bundle.SHARED
