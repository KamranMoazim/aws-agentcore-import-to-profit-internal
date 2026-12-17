"""Day 22 infrastructure: the triage agent's Runtime, Gateway and Memory, one identity end to end,
and an IAM simulation that shows the agent's role can't touch data, money or email."""
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path

from tests.infra.test_documents import app_template
from tests.infra.test_exceptions import DATA_API
from tests.infra.test_stacks import _role_actions, resources
from truemargin.triage import memory_rules, tools
from truemargin_stack.triage import AGENT_IMAGE_FILES, GATEWAY_NAME, RUNTIME_ACTIONS, RUNTIME_NAME

ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def tpl():
    return app_template().to_json()["Resources"]


def by_type(kind):
    return {k: r["Properties"] for k, r in tpl().items() if r["Type"] == kind}


def runtime():
    [(_, rt)] = [(k, r) for k, r in by_type("AWS::BedrockAgentCore::Runtime").items()
                 if r["AgentRuntimeName"] == RUNTIME_NAME]
    return rt


def gateway():
    [(gid, gw)] = [(k, g) for k, g in by_type("AWS::BedrockAgentCore::Gateway").items()
                   if g["Name"] == GATEWAY_NAME]    # day 5 adds the document reviewer's Gateway
    return gid, gw


def statements_of(role_id: str) -> list[dict]:
    out = list((tpl()[role_id]["Properties"].get("Policies") or []))
    out = [st for p in out for st in p["PolicyDocument"]["Statement"]]
    for r in tpl().values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"]["Roles"]:
            out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def _list(v):
    return v if isinstance(v, list) else [v]


def allowed(role_id: str, action: str) -> bool:
    """A small IAM simulation: is `action` allowed on any resource by any Allow statement of the role?

    Statements are Allow-only here (CDK writes no Deny), and a role with no managed policies has
    nothing else to grant. Wildcards in actions match as IAM does, case-insensitively."""
    assert not tpl()[role_id]["Properties"].get("ManagedPolicyArns"), "a managed policy grants more than we can see"
    for st in statements_of(role_id):
        if st.get("Effect", "Allow") == "Allow" and any(
                fnmatchcase(action.lower(), a.lower()) for a in _list(st["Action"])):
            return True
    return False


def role_of_runtime() -> str:
    return runtime()["RoleArn"]["Fn::GetAtt"][0]


FORBIDDEN = (
    # the database, directly or through the Data API, and the secret that opens it
    "rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction", "rds:ModifyDBCluster",
    "secretsmanager:GetSecretValue", "kms:Decrypt",
    # documents and every other bucket
    "s3:GetObject", "s3:PutObject", "s3:DeleteObject",
    # email and messages
    "ses:SendEmail", "ses:SendRawEmail", "sns:Publish", "sqs:SendMessage",
    # calling the tool Lambdas, or any Lambda, around the Gateway
    "lambda:InvokeFunction", "states:SendTaskSuccess", "events:PutEvents",
    # changing its own rights, or anyone's
    "iam:PassRole", "iam:PutRolePolicy", "sts:AssumeRole",
    # AgentCore pieces that would widen what it can reach
    "bedrock-agentcore:InvokeGateway", "bedrock-agentcore:CreateGatewayTarget", "bedrock-agentcore:UpdateGateway",
    "bedrock-agentcore:DeleteMemoryRecord", "bedrock-agentcore:GetResourceOauth2Token",
    "bedrock-agentcore:GetResourceApiKey", "bedrock-agentcore:InvokeAgentRuntime",
    # payments: none exist yet (day 26), and none ever will for this role
    "dynamodb:PutItem", "execute-api:Invoke", "apigateway:POST",
)


def test_iam_simulation_the_agent_role_cannot_reach_data_money_or_email():
    role = role_of_runtime()
    assert [a for a in FORBIDDEN if allowed(role, a)] == []


def test_every_right_the_agent_role_has_is_on_the_written_list():
    actions = {a for st in statements_of(role_of_runtime()) for a in _list(st["Action"])}
    assert actions <= set(RUNTIME_ACTIONS)
    assert "*" not in actions and not [a for a in actions if a.endswith(":*")]
    assert {"bedrock:InvokeModel", "bedrock-agentcore:CreateEvent", "bedrock-agentcore:RetrieveMemoryRecords"} <= actions


def test_memory_rights_are_on_its_own_memory_only():
    [mem_id] = list(by_type("AWS::BedrockAgentCore::Memory"))
    for st in statements_of(role_of_runtime()):
        if any(a.startswith("bedrock-agentcore:") for a in _list(st["Action"])):
            assert st["Resource"] == {"Fn::GetAtt": [mem_id, "MemoryArn"]}


def test_the_gateway_and_the_runtime_check_the_same_cognito_token():
    _, gw = gateway()
    jwt = gw["AuthorizerConfiguration"]["CustomJWTAuthorizer"]
    assert (gw["Name"], gw["AuthorizerType"], gw["ProtocolType"]) == (GATEWAY_NAME, "CUSTOM_JWT", "MCP")
    assert "cognito-idp" in str(jwt["DiscoveryUrl"]) and "openid-configuration" in str(jwt["DiscoveryUrl"])
    [client_id] = [k for k, r in by_type("AWS::Cognito::UserPoolClient").items() if r["ClientName"] == "truemargin-inbox"]
    assert jwt["AllowedClients"] == [{"Ref": client_id}]
    rt = runtime()
    assert rt["AuthorizerConfiguration"]["CustomJWTAuthorizer"] == jwt
    assert rt["RequestHeaderConfiguration"] == {"RequestHeaderAllowlist": ["Authorization"]}


def test_the_runtime_finds_its_gateway_and_memory_by_reference():
    gid, _ = gateway()
    [mem_id] = list(by_type("AWS::BedrockAgentCore::Memory"))
    env = runtime()["EnvironmentVariables"]
    assert env["GATEWAY_URL"] == {"Fn::GetAtt": [gid, "GatewayUrl"]}
    assert env["MEMORY_ID"] == {"Fn::GetAtt": [mem_id, "MemoryId"]}
    assert env["MODEL_ID"] == "us.anthropic.claude-sonnet-5"


def _fn_id(name):
    return next(k for k, r in by_type("AWS::Lambda::Function").items() if r.get("FunctionName") == name)


def test_gateway_targets_one_reads_one_proposes_and_day_23s_settles():
    gid, _ = gateway()
    targets = {t["Name"]: t for t in by_type("AWS::BedrockAgentCore::GatewayTarget").values()
               if t["GatewayIdentifier"] == {"Fn::GetAtt": [gid, "GatewayIdentifier"]}}
    assert set(targets) == {tools.READ_TARGET, tools.PROPOSE_TARGET, tools.RESOLVE_TARGET}
    for name, fn in ((tools.READ_TARGET, "truemargin-triage-read"), (tools.PROPOSE_TARGET, "truemargin-triage-propose"),
                     (tools.RESOLVE_TARGET, "truemargin-triage-resolve")):
        t = targets[name]
        assert t["GatewayIdentifier"] == {"Fn::GetAtt": [gid, "GatewayIdentifier"]}
        assert t["CredentialProviderConfigurations"] == [{"CredentialProviderType": "GATEWAY_IAM_ROLE"}]
        target = t["TargetConfiguration"]["Mcp"]["Lambda"]
        assert target["LambdaArn"] == {"Fn::GetAtt": [_fn_id(fn), "Arn"]}
        assert [x["Name"] for x in target["ToolSchema"]["InlinePayload"]] == [
            x["name"] for x in tools.gateway_tools(name)]
    [propose] = targets[tools.PROPOSE_TARGET]["TargetConfiguration"]["Mcp"]["Lambda"]["ToolSchema"]["InlinePayload"]
    assert propose["InputSchema"]["Properties"]["evidence"]["Items"] == {"Type": "string"}


def test_the_gateway_role_invokes_its_tool_lambdas_and_nothing_else():
    _, gw = gateway()
    role = gw["RoleArn"]["Fn::GetAtt"][0]
    sts = [st for st in statements_of(role) if st["Action"] == "lambda:InvokeFunction"]
    assert len(sts) == 1
    assert sts[0]["Resource"] == [{"Fn::GetAtt": [_fn_id("truemargin-triage-read"), "Arn"]},
                                  {"Fn::GetAtt": [_fn_id("truemargin-triage-propose"), "Arn"]},
                                  {"Fn::GetAtt": [_fn_id("truemargin-triage-resolve"), "Arn"]}]
    others = {a for st in statements_of(role) if st is not sts[0] for a in _list(st["Action"])}
    assert others <= {"bedrock-agentcore:GetPolicyEngine", "bedrock-agentcore:AuthorizeAction",
                      "bedrock-agentcore:PartiallyAuthorizeActions"}      # day 23: asking the policy engine


def test_the_tool_lambdas_read_the_database_and_cannot_call_a_model_or_send():
    for fn in ("truemargin-triage-read", "truemargin-triage-propose", "truemargin-triage-resolve"):
        actions = _role_actions(app_template(), fn)
        assert DATA_API <= actions
        assert not {a for a in actions if a.startswith(("bedrock", "ses:", "sns:", "s3:", "lambda:"))}


def test_only_the_triage_api_starts_the_worker_and_only_the_worker_may_reach_the_runtime():
    api = _role_actions(app_template(), "truemargin-triage-api")
    assert "lambda:InvokeFunction" in api and not {a for a in api if a.startswith("bedrock")}
    worker = _role_actions(app_template(), "truemargin-triage-worker")
    assert not {a for a in worker if a.startswith(("bedrock", "lambda:", "ses:"))}   # it calls with the person's token


def test_the_routes_sit_behind_the_inbox_cognito_authorizer():
    routes = {r["RouteKey"]: r for r in by_type("AWS::ApiGatewayV2::Route").values()}
    for key in ("POST /exceptions/{id}/triage", "GET /exceptions/{id}/decisions"):
        assert routes[key]["AuthorizationType"] == "JWT"
        assert routes[key]["AuthorizerId"] == routes["GET /exceptions/{id}"]["AuthorizerId"]


def test_memory_keeps_supplier_working_context_and_lets_raw_events_expire():
    [mem] = by_type("AWS::BedrockAgentCore::Memory").values()
    assert mem["EventExpiryDuration"] == memory_rules.EVENT_EXPIRY_DAYS == 30
    [strategy] = mem["MemoryStrategies"]
    sem = strategy["SemanticMemoryStrategy"]
    assert sem["Namespaces"] == ["/suppliers/{actorId}/working-context"]
    assert sem["RecordExpiryDurationDays"] == memory_rules.RECORD_EXPIRY_DAYS


def test_the_agent_image_holds_its_contract_and_no_database_code():
    docker = (ROOT / "agents/triage/Dockerfile").read_text()
    copied = [line for line in docker.splitlines() if line.startswith("COPY")]
    assert not [c for c in copied if " db/" in c or "lambdas/" in c or "integrations/" in c]
    assert "!truemargin/triage/agent_contract.py" in AGENT_IMAGE_FILES
    assert not [f for f in AGENT_IMAGE_FILES if f.startswith("!db") or f.startswith("!lambdas")]
