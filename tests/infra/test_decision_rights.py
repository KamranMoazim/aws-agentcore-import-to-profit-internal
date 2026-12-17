"""Day 23 infrastructure: the policy engine on the triage Gateway, one Cedar policy per statement in
policies/decision_rights.cedar, LOG_ONLY until someone deploys with -c policy_mode=ENFORCE."""
import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from tests.infra.test_triage import _fn_id, _list, by_type, gateway, statements_of, tpl
from truemargin.triage import cedar
from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack
from truemargin_stack.triage import GATEWAY_NAME, POLICY_ACTIONS, POLICY_ENGINE_NAME


def engine():
    [(eid, e)] = list(by_type("AWS::BedrockAgentCore::PolicyEngine").items())
    return eid, e


def test_one_policy_engine_attached_to_the_gateway_in_log_only_by_default():
    eid, e = engine()
    assert e["Name"] == POLICY_ENGINE_NAME
    _, gw = gateway()
    assert gw["PolicyEngineConfiguration"] == {"Arn": {"Fn::GetAtt": [eid, "PolicyEngineArn"]}, "Mode": "LOG_ONLY"}


def test_one_policy_per_statement_each_naming_this_gateway():
    eid, _ = engine()
    gid, _ = gateway()
    policies = {p["Name"]: p for p in by_type("AWS::BedrockAgentCore::Policy").values()}
    assert list(policies) == [pid for pid, _ in cedar.statements()]
    for pid, stmt in cedar.statements():
        p = policies[pid]
        assert p["PolicyEngineId"] == {"Fn::GetAtt": [eid, "PolicyEngineId"]}
        assert p["ValidationMode"] == "FAIL_ON_ANY_FINDINGS"
        body = p["Definition"]["Cedar"]["Statement"]
        assert "Fn::Join" in body, pid                    # the gateway's ARN is filled in at deploy time
        parts = body["Fn::Join"][1]
        assert {"Fn::GetAtt": [gid, "GatewayArn"]} in parts
        assert "".join(x for x in parts if isinstance(x, str)) == stmt.replace(cedar.GATEWAY, "")
        assert cedar.GATEWAY not in str(parts)


def test_the_gateway_role_may_ask_its_own_policy_engine_and_nothing_more():
    eid, _ = engine()
    _, gw = gateway()
    role = gw["RoleArn"]["Fn::GetAtt"][0]
    [st] = [st for st in statements_of(role) if st["Action"] != "lambda:InvokeFunction"]
    assert sorted(_list(st["Action"])) == sorted(POLICY_ACTIONS)
    engine_arn, gw_arns = st["Resource"]
    assert engine_arn == {"Fn::GetAtt": [eid, "PolicyEngineArn"]}
    assert f":gateway/{GATEWAY_NAME}-*" in str(gw_arns)


def test_the_resolve_lambda_reads_the_database_and_nothing_else():
    from tests.infra.test_exceptions import DATA_API
    from tests.infra.test_stacks import _role_actions
    from tests.infra.test_documents import app_template
    actions = _role_actions(app_template(), "truemargin-triage-resolve")
    assert DATA_API <= actions
    assert not {a for a in actions if a.startswith(("bedrock", "ses:", "sns:", "s3:", "lambda:", "states:"))}
    assert _fn_id("truemargin-triage-resolve") in tpl()


def _app(mode: str) -> dict:
    app = cdk.App(context={"policy_mode": mode})
    env = cdk.Environment(account="111122223333", region="us-east-1")
    data = DataStack(app, "TrueMarginData", env=env)
    res = Template.from_stack(AppStack(app, "TrueMarginApp", data=data, env=env)).to_json()["Resources"]
    return next(r["Properties"] for r in res.values() if r["Type"] == "AWS::BedrockAgentCore::Gateway"
                and r["Properties"]["Name"] == GATEWAY_NAME)       # day 5 adds the reviewer's Gateway


def test_enforce_is_one_context_flag_and_nothing_else_is_accepted():
    assert _app("ENFORCE")["PolicyEngineConfiguration"]["Mode"] == "ENFORCE"
    with pytest.raises(ValueError, match="policy_mode must be one of LOG_ONLY, ENFORCE"):
        _app("OFF")
