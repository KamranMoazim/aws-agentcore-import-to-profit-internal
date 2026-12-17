"""Day 5 infrastructure: the reviewer agent's tools are read-only, by IAM, and the RaiseFlags step.

Every "must not" for the reviewer in PLAN.md's "Who may do what" is checked against the policies
CDK synthesizes, with tests/support/iam.py. Nothing here calls AWS.
"""
import json

import pytest

from agents.document_reviewer.bedrock import MODEL_ID
from tests.infra.test_documents import app_template, definition, event, stubs
from tests.infra.test_packing import DATA_API
from tests.infra.test_stacks import resources, templates
from tests.support import asl, iam

WRITES = [
    "rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
    "secretsmanager:GetSecretValue", "s3:PutObject", "s3:DeleteObject", "events:PutEvents", "ses:SendEmail",
    "ses:SendRawEmail", "states:SendTaskSuccess", "states:StartExecution", "lambda:InvokeFunction",
    "dynamodb:PutItem", "sqs:SendMessage", "sns:Publish", "kms:Decrypt", "iam:PassRole",
    "bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:CreateEvent", "bedrock-agentcore:UpdateGateway",
    "bedrock:InvokeModel*", "execute-api:Invoke",
]


def tpl():
    return app_template().to_json()


REVIEWER_RUNTIME = "truemargin_document_reviewer"     # day 7 adds a second runtime; pick ours by name


def reviewer_runtime(t: dict) -> dict:
    [rt] = [r["Properties"] for r in t["Resources"].values()
            if r["Type"] == "AWS::BedrockAgentCore::Runtime" and r["Properties"]["AgentRuntimeName"] == REVIEWER_RUNTIME]
    return rt


def runtime_statements():
    t = tpl()
    return iam.statements_of_role(t, reviewer_runtime(t)["RoleArn"]["Fn::GetAtt"][0])


def tools_statements():
    t = tpl()
    return iam.statements_of_role(t, iam.role_of_function(t, "truemargin-reviewer-tools"))


GATEWAY_NAME = "truemargin-reviewer"


def reviewer_gateway_id(t: dict) -> str:
    """Day 22 adds a second Gateway (triage), so pick this one by name."""
    [gid] = [k for k, r in t["Resources"].items()
             if r["Type"] == "AWS::BedrockAgentCore::Gateway" and r["Properties"]["Name"] == GATEWAY_NAME]
    return gid


def gateway_statements():
    t = tpl()
    gw = t["Resources"][reviewer_gateway_id(t)]["Properties"]
    return iam.statements_of_role(t, gw["RoleArn"]["Fn::GetAtt"][0])


# ---- the agent's own role ------------------------------------------------------------------------

@pytest.mark.parametrize("action", [a for a in WRITES if a not in ("bedrock:InvokeModel*",)])
def test_the_runtime_role_cannot_touch_data_money_mail_or_workflows(action):
    assert iam.allows(runtime_statements(), action) == [], action


def test_the_runtime_role_may_invoke_one_pinned_model_and_one_gateway():
    st = runtime_statements()
    [model] = iam.allows(st, "bedrock:InvokeModel")
    assert all(MODEL_ID.split(".", 1)[1] in r for r in model["Resource"]) and "*" not in json.dumps(model["Resource"])
    assert iam.allows(st, "bedrock:InvokeModelWithResponseStream") == []
    [gw] = iam.allows(st, "bedrock-agentcore:InvokeGateway")
    assert gw["Resource"] == {"Fn::GetAtt": [reviewer_gateway_id(tpl()), "GatewayArn"]}


def test_everything_else_the_runtime_role_holds_is_logs_traces_metrics_and_its_image():
    allowed_prefixes = ("logs:", "xray:", "cloudwatch:PutMetricData", "ecr:", "bedrock-agentcore:GetWorkloadAccessToken",
                        "bedrock:InvokeModel", "bedrock-agentcore:InvokeGateway")
    assert all(a.startswith(allowed_prefixes) for a in iam.actions(runtime_statements()))


def test_the_runtime_knows_its_model_and_gateway_and_nothing_secret():
    rt = reviewer_runtime(tpl())
    env = rt["EnvironmentVariables"]
    assert env["MODEL_ID"] == MODEL_ID == "us.anthropic.claude-sonnet-5"
    assert env["GATEWAY_URL"]["Fn::GetAtt"][1] == "GatewayUrl"
    assert set(env) == {"MODEL_ID", "GATEWAY_URL"}
    assert rt["NetworkConfiguration"] == {"NetworkMode": "PUBLIC"} and rt["ProtocolConfiguration"] == "HTTP"


# ---- the Gateway and its one target ---------------------------------------------------------------

def test_the_gateway_takes_only_signed_requests_and_speaks_mcp():
    gw = tpl()["Resources"][reviewer_gateway_id(tpl())]["Properties"]
    assert gw["AuthorizerType"] == "AWS_IAM" and gw["ProtocolType"] == "MCP"


def test_the_gateway_has_one_target_with_three_read_tools():
    gid = reviewer_gateway_id(tpl())
    [target] = [t for t in resources(app_template(), "AWS::BedrockAgentCore::GatewayTarget")
                if t["GatewayIdentifier"] == {"Fn::GetAtt": [gid, "GatewayIdentifier"]}]
    tools = target["TargetConfiguration"]["Mcp"]["Lambda"]["ToolSchema"]["InlinePayload"]
    assert [t["Name"] for t in tools] == ["get_document", "get_fields", "get_po"]
    for t in tools:
        assert t["Name"].startswith("get_") and "Read only." in t["Description"]
    assert target["CredentialProviderConfigurations"] == [{"CredentialProviderType": "GATEWAY_IAM_ROLE"}]


def test_the_gateway_role_can_only_invoke_the_tools_function():
    st = gateway_statements()
    assert iam.actions(st) == {"lambda:InvokeFunction"}
    fn_id = iam.role_of_function(tpl(), "truemargin-reviewer-tools").replace("ServiceRole1A3DF672", "")
    for s in st:
        assert all(fn_id in json.dumps(r) for r in s["Resource"])


# ---- the tools Lambda --------------------------------------------------------------------------------

def test_the_tools_function_can_run_single_statements_with_the_reader_secret_only():
    st = tools_statements()
    assert iam.actions(st) == {"rds-data:ExecuteStatement", "secretsmanager:GetSecretValue", "kms:Decrypt"}
    for action in ("rds-data:BatchExecuteStatement", "rds-data:BeginTransaction", "rds-data:CommitTransaction",
                   "secretsmanager:PutSecretValue", "events:PutEvents", "s3:GetObject", "bedrock:InvokeModel"):
        assert iam.allows(st, action) == [], action
    [secret] = iam.allows(st, "secretsmanager:GetSecretValue")
    assert "ReaderSecret" in json.dumps(secret["Resource"]) and "AuroraSecret" not in json.dumps(secret["Resource"])


def test_the_tools_function_logs_in_as_the_reader():
    fn = next(f for f in resources(app_template(), "AWS::Lambda::Function")
              if f.get("FunctionName") == "truemargin-reviewer-tools")
    assert "ReaderSecret" in json.dumps(fn["Environment"]["Variables"]["SECRET_ARN"])
    assert fn["Timeout"] == 30 and fn["Architectures"] == ["arm64"] and "VpcConfig" not in fn


def test_the_reader_secret_is_encrypted_and_plain_enough_for_alter_role():
    data, _ = templates()
    secrets = [s for s in resources(data, "AWS::SecretsManager::Secret") if s.get("Name") == "truemargin/db/reader"]
    [s] = secrets
    assert s["KmsKeyId"] and s["GenerateSecretString"]["ExcludePunctuation"] is True
    assert json.loads(s["GenerateSecretString"]["SecretStringTemplate"]) == {"username": "truemargin_reader"}


def test_the_migrator_may_read_the_reader_secret_to_set_its_password():
    t = tpl()
    st = iam.statements_of_role(t, iam.role_of_function(t, "truemargin-migrate"))
    assert any("ReaderSecret" in json.dumps(s["Resource"]) for s in iam.allows(st, "secretsmanager:GetSecretValue"))


# ---- RaiseFlags ---------------------------------------------------------------------------------------

def test_raise_flags_puts_only_its_own_events_on_the_default_bus():
    t = tpl()
    st = iam.statements_of_role(t, iam.role_of_function(t, "truemargin-doc-flags"))
    assert iam.actions(st) == DATA_API | {"events:PutEvents"}
    [put] = iam.allows(st, "events:PutEvents")
    assert put["Resource"] == "arn:aws:events:us-east-1:111122223333:event-bus/default"
    assert put["Condition"] == {"StringEquals": {"events:source": "truemargin.exceptions"}}


def test_no_role_of_the_reviewer_can_put_events():
    """The agent's side can't raise, resolve or announce anything: none of its three roles may put events.
    (Other modules' workflows put their own events on the default bus; consumers of "Exception raised"
    should match on source truemargin.exceptions, which only RaiseFlags is granted.)"""
    for st in (runtime_statements(), gateway_statements(), tools_statements()):
        assert iam.allows(st, "events:PutEvents") == []


def test_raise_flags_runs_after_cross_check_with_every_document():
    seen = []
    _, tasks = stubs()
    tasks["RaiseFlags"] = lambda e: seen.append(e) or {"raised": ["doc:7:price_vs_po"], "open": 1, "cleared": []}
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert trace[-3:] == ["CrossCheck", "RaiseFlags", "Done"]
    assert seen == [{"documents": [{"documentId": 7, "status": "extracted", "checks": []}]}]
    assert out["flags"]["raised"] == ["doc:7:price_vs_po"]


def test_a_failed_raise_flags_is_recorded_and_the_run_still_ends_done():
    def boom(e):
        raise asl.TaskFailed("RuntimeError", "2 exception events could not be put on EventBridge")
    _, tasks = stubs()
    tasks["RaiseFlags"] = boom
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert trace[-3:] == ["RaiseFlags", "RaiseFlagsFailed", "Done"]
    assert out["flagsError"]["Error"] == "RuntimeError"


def test_a_failed_cross_check_still_raises_the_document_flags():
    def boom(e):
        raise asl.TaskFailed("DatabaseResumingException", "waking")
    _, tasks = stubs()
    tasks["CrossCheck"] = boom
    trace = []
    asl.run(definition(), event(), tasks, trace=trace)
    assert "RaiseFlags" in trace and trace[-1] == "Done"
