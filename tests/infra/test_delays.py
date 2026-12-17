"""Day 7 infrastructure: the delay rule's event, the agent on AgentCore Runtime, its permissions."""
from functools import lru_cache
from pathlib import Path

from tests.infra.test_documents import app_template
from tests.infra.test_stacks import _role_actions, resources
from truemargin_stack.delays import AGENT_IMAGE_FILES, DEFAULT_MODEL, RUNTIME_NAME, model_arns

ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def tpl():
    return app_template()


def _policies_of(role_logical_id: str) -> list[dict]:
    out = []
    for r in tpl().to_json()["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_logical_id} in r["Properties"]["Roles"]:
            out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def test_one_agent_runtime_with_a_container_and_the_pinned_model():
    [rt] = [r for r in resources(tpl(), "AWS::BedrockAgentCore::Runtime") if r["AgentRuntimeName"] == RUNTIME_NAME]  # days 5 and 22 add one each
    assert rt["AgentRuntimeName"] == RUNTIME_NAME
    assert "ContainerUri" in rt["AgentRuntimeArtifact"]["ContainerConfiguration"]
    assert rt["NetworkConfiguration"] == {"NetworkMode": "PUBLIC"}
    assert rt["ProtocolConfiguration"] == "HTTP"
    assert rt["EnvironmentVariables"] == {"MODEL_ID": DEFAULT_MODEL}


def test_the_agent_can_call_one_model_and_nothing_else():
    [rt] = [r for r in resources(tpl(), "AWS::BedrockAgentCore::Runtime") if r["AgentRuntimeName"] == RUNTIME_NAME]  # days 5 and 22 add one each
    role = rt["RoleArn"]["Fn::GetAtt"][0]
    statements = _policies_of(role)
    actions = set()
    for st in statements:
        actions.update(st["Action"] if isinstance(st["Action"], list) else [st["Action"]])
    assert {"bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"} <= actions
    assert not {a for a in actions if a.startswith(("secretsmanager:", "rds-data:", "events:", "states:", "s3:"))}
    [bedrock] = [s for s in statements if "bedrock:InvokeModel" in s["Action"]]
    assert all("claude-sonnet-5" in str(r) for r in bedrock["Resource"])


def test_a_cross_region_profile_also_needs_the_model_in_each_region():
    class S:
        region, account = "us-east-1", "123456789012"
    arns = model_arns(S, "us.anthropic.claude-sonnet-5")
    assert arns == ["arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-5",
                    "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5"]
    assert model_arns(S, "anthropic.claude-sonnet-5") == [
        "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5"]


def test_the_shipment_delayed_rule_goes_to_the_impact_lambda():
    [rule] = [r for r in resources(tpl(), "AWS::Events::Rule") if r.get("Name") == "truemargin-shipment-delayed"]
    assert rule["EventPattern"] == {"source": ["truemargin.logistics"], "detail-type": ["Shipment Delayed"]}
    assert len(rule["Targets"]) == 1 and rule["Targets"][0]["RetryPolicy"]["MaximumRetryAttempts"] == 2


def test_who_may_do_what():
    impact = _role_actions(tpl(), "truemargin-delay-impact")
    assert "bedrock-agentcore:InvokeAgentRuntime" in impact
    assert "secretsmanager:GetSecretValue" in impact
    assert not {a for a in impact if a.startswith("bedrock:")}          # only the agent calls the model
    api = _role_actions(tpl(), "truemargin-delay-api")
    assert "bedrock-agentcore:InvokeAgentRuntime" not in api and "secretsmanager:GetSecretValue" in api  # Data API
    for name in ("truemargin-t49-webhook", "truemargin-t49-poll"):
        assert "events:PutEvents" in _role_actions(tpl(), name)
    for name in ("truemargin-tracking-api", "truemargin-container-flow", "truemargin-delay-api"):
        assert "events:PutEvents" not in _role_actions(tpl(), name)


def test_tracking_may_put_only_the_delay_event():
    t = tpl().to_json()["Resources"]
    found = 0
    for r in t.values():
        if r["Type"] != "AWS::IAM::Policy":
            continue
        for st in r["Properties"]["PolicyDocument"]["Statement"]:
            cond = st.get("Condition", {}).get("StringEquals", {})
            if st["Action"] == "events:PutEvents" and cond.get("events:source") == "truemargin.logistics":
                assert st["Condition"]["StringEquals"] == {"events:source": "truemargin.logistics",
                                                           "events:detail-type": "Shipment Delayed"}
                found += 1
    assert found == 2


def test_both_routes_need_iam():
    routes = {r["RouteKey"]: r for r in resources(tpl(), "AWS::ApiGatewayV2::Route")}
    for key in ("GET /shipments/{shipmentRef}/delays", "POST /delay-impacts/{impactId}/review"):
        assert routes[key]["AuthorizationType"] == "AWS_IAM"


def test_the_shopify_secret_starts_empty():
    [s] = [s for s in resources(tpl(), "AWS::SecretsManager::Secret") if s.get("Name") == "truemargin/shopify"]
    assert s["SecretString"] == '{"shop":"","token":""}'


def test_the_agent_image_copies_only_its_own_files():
    """The build context is the repo root with everything ignored but an allow-list, so no
    database code, fixture or secret can end up in the image by accident."""
    assert AGENT_IMAGE_FILES[0] == "*"
    allowed = {p[1:] for p in AGENT_IMAGE_FILES[1:]}
    lines = (ROOT / "agents/delay_impact/Dockerfile").read_text().splitlines()
    sources = [w for line in lines if line.startswith("COPY ") for w in line.split()[1:-1]]
    assert sources
    for src in sources:
        assert src in allowed or any(a.endswith("/**") and src.startswith(a[:-2]) for a in allowed), src
    for src in sources:
        assert (ROOT / src).exists(), src
