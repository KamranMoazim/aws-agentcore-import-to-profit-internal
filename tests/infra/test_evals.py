"""Day 27 infrastructure: the eval gate in CodeBuild, and AgentCore Evaluations on live traces,
checked on the synthesized template."""
from __future__ import annotations

import json
import re
from functools import lru_cache

import aws_cdk as cdk
from aws_cdk.assertions import Template

from truemargin.evals import models
from truemargin_stack.evals import BUILTIN_EVALUATORS, EvalsStack, gate_buildspec

PINS = models.load()


@lru_cache(maxsize=1)
def tpl() -> dict:
    app = cdk.App()
    s = EvalsStack(app, "TrueMarginEvals", env=cdk.Environment(account="111122223333", region="us-east-1"))
    return Template.from_stack(s).to_json()


def of_type(kind: str) -> dict[str, dict]:
    return {k: v for k, v in tpl()["Resources"].items() if v["Type"] == kind}


def one(kind: str, **match) -> tuple[str, dict]:
    hits = [(k, v) for k, v in of_type(kind).items()
            if all(v["Properties"].get(a) == b for a, b in match.items())]
    assert len(hits) == 1, (kind, match, len(hits))
    return hits[0]


def statements(role_id: str) -> list[dict]:
    out = []
    for p in of_type("AWS::IAM::Policy").values():
        if any(r.get("Ref") == role_id for r in p["Properties"]["Roles"]):
            out += p["Properties"]["PolicyDocument"]["Statement"]
    return out


def actions(sts: list[dict]) -> set[str]:
    return {a for s in sts for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}


def role_id_of(resource: dict) -> str:
    return resource["Properties"]["ServiceRole" if "ServiceRole" in resource["Properties"] else "Role"]["Fn::GetAtt"][0]


def buildspec() -> dict:
    _, p = one("AWS::CodeBuild::Project", Name="truemargin-eval-gate")
    raw = p["Properties"]["Source"]["BuildSpec"]
    text = raw if isinstance(raw, str) else "".join(x if isinstance(x, str) else "<ARN>" for x in raw["Fn::Join"][1])
    return json.loads(text)


# ---- the offline gate --------------------------------------------------------------------------

def test_the_gate_scores_before_it_deploys_and_stops_on_the_first_failure():
    b = buildspec()
    build = b["phases"]["build"]
    assert build["on-failure"] == "ABORT"
    cmds = build["commands"]
    gate_at = next(i for i, c in enumerate(cmds) if "scripts/run_evals.py" in c)
    deploy_at = next(i for i, c in enumerate(cmds) if "cdk@2 deploy" in c)
    tests_at = next(i for i, c in enumerate(cmds) if "pytest" in c)
    assert tests_at < gate_at < deploy_at == len(cmds) - 1
    # post_build runs even after a failed build phase: nothing may deploy from there
    assert "post_build" not in b["phases"]
    assert " -c " not in cmds[deploy_at] and "--context" not in cmds[deploy_at]   # no model override at deploy
    assert b["env"]["variables"]["DEPLOY"] == "false"


def test_the_gate_report_goes_to_its_report_group_as_junit():
    b = buildspec()
    [(arn, rep)] = b["reports"].items()
    assert rep == {"files": ["evals.xml"], "base-directory": "reports", "file-format": "JUNITXML"}
    assert "--junit reports/evals.xml" in " ".join(b["phases"]["build"]["commands"])
    one("AWS::CodeBuild::ReportGroup", Name="truemargin-evals")


def test_the_buildspec_helper_and_the_stack_agree():
    assert buildspec()["phases"] == gate_buildspec("arn")["phases"]


def test_the_gate_role_cannot_call_a_model_and_deploys_only_through_bootstrap_roles():
    _, p = one("AWS::CodeBuild::Project", Name="truemargin-eval-gate")
    sts = statements(role_id_of(p))
    acts = actions(sts)
    assert not [a for a in acts if a.startswith("bedrock") or a == "*" or a.endswith(":*")]
    assume = [s for s in sts if "sts:AssumeRole" in actions([s])]
    assert len(assume) == 1
    assert "role/cdk-hnb659fds-*-111122223333-us-east-1" in json.dumps(assume[0]["Resource"])
    assert p["Properties"]["TimeoutInMinutes"] == 20


def test_the_source_bucket_is_private_encrypted_and_tls_only():
    [(bid, b)] = of_type("AWS::S3::Bucket").items()
    props = b["Properties"]
    assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"][
        "SSEAlgorithm"] == "AES256"
    assert props["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True, "RestrictPublicBuckets": True}
    assert props["VersioningConfiguration"]["Status"] == "Enabled"
    [pol] = of_type("AWS::S3::BucketPolicy").values()
    deny = pol["Properties"]["PolicyDocument"]["Statement"][0]
    assert deny["Effect"] == "Deny" and deny["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


# ---- live evaluation ---------------------------------------------------------------------------

def test_the_rules_lambda_is_small_and_knows_the_runtimes():
    _, f = one("AWS::Lambda::Function", FunctionName="truemargin-eval-rules")
    p = f["Properties"]
    assert p["Architectures"] == ["arm64"] and p["Timeout"] == 30 and "VpcConfig" not in p
    assert json.loads(p["Environment"]["Variables"]["RUNTIME_AGENTS"]) == {"truemargin_delay_impact": "delay_impact",
                                                                                "truemargin_supplier_comms": "supplier_comms",
                                                                                "truemargin_triage": "triage"}
    acts = actions(statements(role_id_of(f)))
    assert acts <= {"logs:CreateLogStream", "logs:PutLogEvents"}, acts


def test_two_custom_evaluators_one_code_one_judge_on_the_pinned_judge_model():
    _, code = one("AWS::BedrockAgentCore::Evaluator", EvaluatorName="truemargin_forbidden_tools")
    assert code["Properties"]["Level"] == "TRACE"
    lam = code["Properties"]["EvaluatorConfig"]["CodeBased"]["LambdaConfig"]
    assert "EvalRules" in json.dumps(lam["LambdaArn"]) and lam["LambdaTimeoutInSeconds"] == 30
    _, judge = one("AWS::BedrockAgentCore::Evaluator", EvaluatorName="truemargin_evidence_grounded")
    j = judge["Properties"]["EvaluatorConfig"]["LlmAsAJudge"]
    m = j["ModelConfig"]["BedrockEvaluatorModelConfig"]
    assert m["ModelId"] == PINS.judge_model_id and m["InferenceConfig"]["Temperature"] == 0
    assert "{context}" in j["Instructions"] and "{assistant_turn}" in j["Instructions"]
    # ground-truth placeholders can't run online
    assert not any(p in j["Instructions"] for p in ("{expected_response}", "{assertions}", "{expected_tool_trajectory}"))
    assert [c["Label"] for c in j["RatingScale"]["Categorical"]] == ["PASS", "FAIL"]


def test_one_online_evaluation_per_built_agent_each_with_one_service_name():
    configs = of_type("AWS::BedrockAgentCore::OnlineEvaluationConfig")
    by_name = {c["Properties"]["OnlineEvaluationConfigName"]: c["Properties"] for c in configs.values()}
    assert set(by_name) == {"truemargin_live_delay_impact", "truemargin_live_supplier_comms", "truemargin_live_triage"}
    custom = {json.dumps({"Fn::GetAtt": [k, "EvaluatorId"]}) for k in of_type("AWS::BedrockAgentCore::Evaluator")}
    for name, p in by_name.items():
        assert re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", name)
        runtime = "truemargin_" + name.removeprefix("truemargin_live_")
        # the API takes exactly one service name per data source
        assert p["DataSourceConfig"]["CloudWatchLogs"] == {"LogGroupNames": ["aws/spans"],
                                                            "ServiceNames": [f"{runtime}.DEFAULT"]}
        assert p["Rule"]["SamplingConfig"]["SamplingPercentage"] == 100 and p["ExecutionStatus"] == "ENABLED"
        ids = [e["EvaluatorId"] for e in p["Evaluators"]]
        assert ids[:3] == list(BUILTIN_EVALUATORS)
        assert {json.dumps(i) for i in ids[3:]} == custom
        assert p["OutputConfig"]["CloudWatchConfig"]["MetricsNamespace"] == "TrueMargin/Evals"
        assert len(p.get("Description", "")) <= 200


def test_the_execution_role_reads_spans_calls_the_judge_and_the_rules_lambda_only():
    rid, role = next((k, v) for k, v in of_type("AWS::IAM::Role").items() if k.startswith("EvalExecutionRole"))
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": "111122223333"}}
    sts = statements(rid)
    acts = actions(sts)
    for forbidden in ("rds-data", "secretsmanager", "states:", "execute-api", "s3:", "iam:", "sts:"):
        assert not [a for a in acts if a.startswith(forbidden)], forbidden
    invoke = [s for s in sts if "bedrock:InvokeModel" in actions([s])]
    assert len(invoke) == 1 and PINS.judge_model_id in json.dumps(invoke[0]["Resource"])
    lam = [s for s in sts if "lambda:InvokeFunction" in actions([s])]
    assert len(lam) == 1 and "EvalRules" in json.dumps(lam[0]["Resource"])
    metrics = [s for s in sts if "cloudwatch:PutMetricData" in actions([s])]
    assert metrics[0]["Condition"] == {"StringEquals": {"cloudwatch:namespace": "TrueMargin/Evals"}}


def test_every_log_group_expires():
    for g in of_type("AWS::Logs::LogGroup").values():
        assert g["Properties"]["RetentionInDays"] in (7, 30)


def test_the_eval_stack_is_in_the_app():
    src = (models.ROOT / "app.py").read_text()
    assert 'EvalsStack(app, "TrueMarginEvals"' in src
