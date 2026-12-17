"""Day 25 infrastructure: the comms agent can draft and nothing else; one Lambda can send, from one
address; the mail screen reads email and writes exceptions, and can't send or pay.

Day 25 is a nested stack of the app stack, so these checks read both templates as one: the letter
routes stay on the inbox API in the parent, everything else is in the nested template."""
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path

from aws_cdk.assertions import Template

from tests.infra.test_documents import app_stack, app_template
from tests.infra.test_exceptions import DATA_API
from tests.infra.test_triage import FORBIDDEN, _list
from truemargin.comms import tools
from truemargin_stack.comms import AGENT_IMAGE_FILES, DEFAULT_FROM, GATEWAY_NAME, RUNTIME_ACTIONS, RUNTIME_NAME

ROOT = Path(__file__).resolve().parents[2]
SEND = ("ses:SendEmail", "ses:SendRawEmail", "ses:SendBulkEmail", "ses:SendTemplatedEmail")
FUNCTIONS = {"truemargin-comms-tools", "truemargin-comms-worker", "truemargin-comms-api", "truemargin-mail-screen"}


@lru_cache(maxsize=1)
def nested() -> dict:
    return Template.from_stack(app_stack().comms_stack).to_json()["Resources"]


@lru_cache(maxsize=1)
def tpl() -> dict:
    parent = app_template().to_json()["Resources"]
    assert not set(parent) & set(nested())
    return {**parent, **nested()}


def by_type(kind):
    return {k: r["Properties"] for k, r in tpl().items() if r["Type"] == kind}


def statements_of(role_id: str) -> list[dict]:
    out = [st for p in tpl()[role_id]["Properties"].get("Policies") or [] for st in p["PolicyDocument"]["Statement"]]
    for r in tpl().values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"]["Roles"]:
            out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def allowed(role_id: str, action: str) -> bool:
    assert not tpl()[role_id]["Properties"].get("ManagedPolicyArns"), "a managed policy grants more than we can see"
    return any(st.get("Effect", "Allow") == "Allow" and fnmatchcase(action.lower(), a.lower())
               for st in statements_of(role_id) for a in _list(st["Action"]))


def _fn_id(name):
    return next(k for k, r in by_type("AWS::Lambda::Function").items() if r.get("FunctionName") == name)


def _role_actions(fn_name: str) -> set[str]:
    return {a for st in statements_of(_role_of(fn_name)) for a in _list(st["Action"])}


def runtime():
    [rt] = [r for r in by_type("AWS::BedrockAgentCore::Runtime").values() if r["AgentRuntimeName"] == RUNTIME_NAME]
    return rt


def comms_gateway():
    [(gid, gw)] = [(k, g) for k, g in by_type("AWS::BedrockAgentCore::Gateway").items() if g["Name"] == GATEWAY_NAME]
    return gid, gw


def role_ids_that_may(action: str) -> list[str]:
    """Every role in the app whose own statements allow `action`. Lambda roles also carry the basic
    execution managed policy, which grants logs only."""
    roles = [k for k, r in tpl().items() if r["Type"] == "AWS::IAM::Role"]
    return [r for r in roles if any(fnmatchcase(action.lower(), a.lower())
                                    for st in statements_of(r) if st.get("Effect", "Allow") == "Allow"
                                    for a in _list(st["Action"]))]


def test_the_agent_role_cannot_send_read_data_or_pay():
    role = runtime()["RoleArn"]["Fn::GetAtt"][0]
    assert [a for a in FORBIDDEN + SEND if allowed(role, a)] == []
    actions = {a for st in statements_of(role) for a in _list(st["Action"])}
    assert actions <= set(RUNTIME_ACTIONS)
    assert not [a for a in actions if a.startswith("bedrock-agentcore:")]    # no memory: a letter needs none


def test_the_gateway_offers_two_tools_and_none_sends():
    gid, gw = comms_gateway()
    assert gw["AuthorizerType"] == "CUSTOM_JWT"
    [target] = [t for t in by_type("AWS::BedrockAgentCore::GatewayTarget").values()
                if t["GatewayIdentifier"] == {"Fn::GetAtt": [gid, "GatewayIdentifier"]}]
    assert target["Name"] == tools.TARGET
    lam = target["TargetConfiguration"]["Mcp"]["Lambda"]
    assert lam["LambdaArn"] == {"Fn::GetAtt": [_fn_id("truemargin-comms-tools"), "Arn"]}
    names = [t["Name"] for t in lam["ToolSchema"]["InlinePayload"]]
    assert names == ["get_letter_facts", "save_draft"]
    props = {p.lower() for t in lam["ToolSchema"]["InlinePayload"] for p in t["InputSchema"]["Properties"]}
    assert not {p for p in props if any(w in p for w in ("to", "recipient", "email", "address", "send"))
                if p not in ("subject_en", "subject_zh")}


def test_the_gateway_role_invokes_the_tools_lambda_and_nothing_else():
    _, gw = comms_gateway()
    sts = statements_of(gw["RoleArn"]["Fn::GetAtt"][0])
    assert [(st["Action"], st["Resource"]) for st in sts] == [
        ("lambda:InvokeFunction", {"Fn::GetAtt": [_fn_id("truemargin-comms-tools"), "Arn"]})]


def test_the_runtime_and_the_gateway_check_the_inbox_token():
    _, gw = comms_gateway()
    rt = runtime()
    assert gw["AuthorizerConfiguration"]["CustomJWTAuthorizer"] == rt["AuthorizerConfiguration"]["CustomJWTAuthorizer"]
    assert rt["EnvironmentVariables"]["GATEWAY_URL"]["Fn::GetAtt"][1] == "GatewayUrl"


def test_only_the_comms_api_may_send_email_and_only_from_one_address():
    assert role_ids_that_may("ses:SendEmail") == [_role_of("truemargin-comms-api")]
    [st] = [st for st in statements_of(_role_of("truemargin-comms-api")) if st["Action"] == "ses:SendEmail"]
    assert st["Condition"] == {"StringEquals": {"ses:FromAddress": DEFAULT_FROM}}
    assert "*" not in _list(st["Resource"])
    for a in SEND[1:]:
        assert role_ids_that_may(a) == []


def _role_of(fn_name: str) -> str:
    return tpl()[_fn_id(fn_name)]["Properties"]["Role"]["Fn::GetAtt"][0]


def test_the_tools_lambda_reads_and_writes_letters_and_cannot_send():
    actions = _role_actions("truemargin-comms-tools")
    assert DATA_API <= actions
    assert not {a for a in actions if a.startswith(("bedrock", "ses:", "sns:", "s3:", "lambda:"))}


def test_the_worker_reaches_the_agent_with_the_persons_token_and_cannot_send():
    worker = _role_actions("truemargin-comms-worker")
    assert not {a for a in worker if a.startswith(("bedrock", "lambda:", "ses:"))}
    api = _role_actions("truemargin-comms-api")
    assert "lambda:InvokeFunction" in api and not {a for a in api if a.startswith("bedrock")}


def test_the_mail_screen_reads_mail_and_writes_exceptions_and_nothing_more():
    actions = _role_actions("truemargin-mail-screen")
    assert DATA_API <= actions
    assert not {a for a in actions if a.startswith(("bedrock", "ses:", "sns:", "lambda:", "states:"))}
    assert not {a for a in actions if a.startswith("s3:") and ("Put" in a or "Delete" in a)}
    rules = [r for r in by_type("AWS::Events::Rule").values()
             if any(t["Arn"] == {"Fn::GetAtt": [_fn_id("truemargin-mail-screen"), "Arn"]} for t in r["Targets"])]
    [rule] = rules
    assert rule["EventPattern"]["detail"]["object"]["key"] == [{"prefix": "mail/"}]


def test_the_letter_routes_sit_behind_the_inbox_cognito_authorizer():
    routes = {r["RouteKey"]: r for r in by_type("AWS::ApiGatewayV2::Route").values()}
    for key in ("GET /exceptions/{id}/letters", "POST /exceptions/{id}/letters",
                "POST /letters/{id}/send", "POST /letters/{id}/reject"):
        assert routes[key]["AuthorizationType"] == "JWT"
        assert routes[key]["AuthorizerId"] == routes["GET /exceptions/{id}"]["AuthorizerId"]


def test_the_agent_image_holds_its_contract_and_no_database_or_email_code():
    docker = (ROOT / "agents/supplier_comms/Dockerfile").read_text()
    copied = " ".join(line for line in docker.splitlines() if line.startswith("COPY"))
    assert " db/" not in copied and "lambdas/" not in copied and "bank_change" not in copied
    assert "truemargin/comms/letters.py" in copied and "!truemargin/comms/letters.py" in AGENT_IMAGE_FILES
    assert "boto3" not in (ROOT / "agents/supplier_comms/main.py").read_text()


def test_day_25_lives_in_its_own_nested_stack_and_the_app_stack_stays_under_the_limit():
    parent = app_template().to_json()["Resources"]
    assert len(parent) < 500 and len(nested()) < 500
    names = {r["Properties"].get("FunctionName") for r in nested().values() if r["Type"] == "AWS::Lambda::Function"}
    assert names == FUNCTIONS
    for f in (r["Properties"] for r in nested().values() if r["Type"] == "AWS::Lambda::Function"):
        assert f["Runtime"] == "python3.13" and f["Architectures"] == ["arm64"] and "VpcConfig" not in f
    assert not {r["Properties"].get("FunctionName") for r in parent.values()
                if r["Type"] == "AWS::Lambda::Function"} & FUNCTIONS
