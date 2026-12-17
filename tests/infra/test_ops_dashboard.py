"""Day 28 infrastructure: the daily KPI run, its dashboard, five alarms to one SNS topic, least
privilege, and Transaction Search only when asked for."""
import json
from functools import lru_cache

import aws_cdk as cdk
from aws_cdk.assertions import Template

from tests.infra.test_stacks import _role_actions, resources, templates
from truemargin.ops import report
from truemargin_stack import ops_dashboard as od
from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack

DATA_API = {"rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
            "rds-data:CommitTransaction", "rds-data:RollbackTransaction",
            "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "kms:Decrypt"}


def app():
    return templates()[1]


@lru_cache(maxsize=1)
def with_search():
    a = cdk.App(context={"transaction_search": "on",
                         "agentcore_usage_log_group": "/aws/vendedlogs/bedrock-agentcore/truemargin-usage"})
    env = cdk.Environment(account="111122223333", region="us-east-1")
    data = DataStack(a, "TrueMarginData", env=env)
    return Template.from_stack(AppStack(a, "TrueMarginApp", data=data, env=env))


def _flat(v):
    """A dashboard body is an Fn::Join of strings and tokens: flatten it to text."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict) and "Fn::Join" in v:
        return "".join(_flat(x) for x in v["Fn::Join"][1])
    if isinstance(v, list):
        return "".join(_flat(x) for x in v)
    return "<token>"


def body():
    [d] = [d for d in resources(app(), "AWS::CloudWatch::Dashboard") if d["DashboardName"] == od.DASHBOARD_NAME]
    return json.loads(_flat(d["DashboardBody"]).replace("<token>", "TOKEN"))


def ops_alarms(tpl=None):
    return {a["AlarmName"]: a for a in resources(tpl or app(), "AWS::CloudWatch::Alarm")
            if a["AlarmName"].startswith("truemargin-ops-")}


def _statements(tpl, fn_name):
    t = tpl.to_json()
    fn = next(r for r in t["Resources"].values()
              if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == fn_name)
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    return [st for r in t["Resources"].values()
            if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
            for st in r["Properties"]["PolicyDocument"]["Statement"]]


def test_the_kpi_run_is_daily_and_carries_its_prices():
    app().has_resource_properties("AWS::Events::Rule", {
        "Name": "truemargin-ops-kpis", "ScheduleExpression": "cron(30 22 * * ? *)"})
    [fn] = [f for f in resources(app(), "AWS::Lambda::Function") if f.get("FunctionName") == "truemargin-ops-kpis"]
    env = fn["Environment"]["Variables"]
    assert env["METRIC_NAMESPACE"] == report.NAMESPACE and env["READ_SPANS"] == "false"
    assert json.loads(env["PRICES_JSON"])["version"] == "2026-12-17"
    assert {"truemargin_triage", "truemargin_delay_impact"} <= set(json.loads(env["RUNTIME_MODELS"]))
    assert sum(len(k) + len(v) for k, v in env.items() if isinstance(v, str)) < 4096   # Lambda's env limit


def test_five_alarms_all_go_to_the_ops_topic():
    alarms = ops_alarms()
    assert len(alarms) == 5
    topic = next(k for k, r in app().to_json()["Resources"].items()
                 if r["Type"] == "AWS::SNS::Topic" and r["Properties"].get("TopicName") == od.TOPIC_NAME)
    assert all(a["AlarmActions"] == [{"Ref": topic}] for a in alarms.values())
    got = {n: (a["MetricName"], a["ComparisonOperator"], a["Threshold"]) for n, a in alarms.items()}
    assert got == {
        "truemargin-ops-landed-cost-jump": ("LandedCostJumpMax", "GreaterThanThreshold", 5),
        "truemargin-ops-fleet-cap": ("FleetCapUsedPct", "GreaterThanOrEqualToThreshold", 80),
        "truemargin-ops-cost-per-shipment": ("CostPerShipmentMaxUsd", "GreaterThanThreshold", 3),
        "truemargin-ops-kpis-failed": ("Errors", "GreaterThanThreshold", 0),
        "truemargin-ops-kpis-missing": ("OpenExceptionsOver7Days", "LessThanThreshold", 1),
    }
    assert alarms["truemargin-ops-kpis-missing"]["TreatMissingData"] == "breaching"
    assert all(a["Period"] == 86400 for a in alarms.values())


def test_the_topic_refuses_plain_http():
    pol = [p for p in resources(app(), "AWS::SNS::TopicPolicy")
           if any(s.get("Condition", {}).get("Bool", {}).get("aws:SecureTransport") == "false"
                  for s in p["PolicyDocument"]["Statement"])]
    assert len(pol) >= 2                                  # day 21's topic and this one


def test_the_dashboard_shows_every_published_metric():
    b = body()
    text = json.dumps(b)
    used = {m for m in report.METRICS if f'"{m}"' in text}
    assert used == set(report.METRICS)
    kinds = [w["type"] for w in b["widgets"]]
    assert kinds.count("log") == 2 and kinds.count("alarm") == 1 and kinds.count("text") == 1
    assert kinds.count("metric") >= 6
    assert 'SEARCH(\'{AWS/Bedrock-AgentCore,Name,Resource,Service} MetricName=\\"Invocations\\"' in text
    assert "truemargin_triage" in text and "truemargin_delay_impact" in text
    logs = [w["properties"] for w in b["widgets"] if w["type"] == "log"]
    assert any("SOURCE 'aws/spans'" in w["query"] for w in logs)
    assert any(f"filter kind = '{report.LOG_KIND}'" in w["query"] for w in logs)


def test_least_privilege_for_the_kpi_run():
    sts = _statements(app(), "truemargin-ops-kpis")
    actions = _role_actions(app(), "truemargin-ops-kpis")
    assert actions - DATA_API == {"cloudwatch:PutMetricData", "logs:StartQuery", "logs:GetQueryResults"}
    for st in sts:
        acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        assert not any("*" in a for a in acts)
        if st["Resource"] == "*":
            # the two actions with no resource type; PutMetricData is held to our namespace
            assert acts in (["cloudwatch:PutMetricData"], ["logs:GetQueryResults"])
            if acts == ["cloudwatch:PutMetricData"]:
                assert st["Condition"] == {"StringEquals": {"cloudwatch:namespace": report.NAMESPACE}}
    [start] = [st for st in sts if st["Action"] == "logs:StartQuery"]
    assert ":log-group:aws/spans:*" in _flat(start["Resource"])


def test_transaction_search_is_off_unless_asked_for():
    assert resources(app(), "AWS::XRay::TransactionSearchConfig") == []
    assert resources(app(), "AWS::Logs::ResourcePolicy") == []


def test_with_transaction_search_xray_may_write_spans_and_the_run_reads_them():
    t = with_search()
    [cfg] = resources(t, "AWS::XRay::TransactionSearchConfig")
    assert cfg["IndexingPercentage"] == 1                  # 1% indexed is the free tier [confirm]
    [rp] = resources(t, "AWS::Logs::ResourcePolicy")
    doc = json.loads(_flat(rp["PolicyDocument"]).replace("<token>", "X"))
    [st] = doc["Statement"]
    assert st["Principal"] == {"Service": "xray.amazonaws.com"} and st["Action"] == "logs:PutLogEvents"
    assert any("aws/spans:*" in r for r in st["Resource"])
    assert "aws:SourceAccount" in st["Condition"]["StringEquals"]
    [fn] = [f for f in resources(t, "AWS::Lambda::Function") if f.get("FunctionName") == "truemargin-ops-kpis"]
    assert fn["Environment"]["Variables"]["READ_SPANS"] == "true"
    [start] = [st for st in _statements(t, "truemargin-ops-kpis") if st["Action"] == "logs:StartQuery"]
    assert len(start["Resource"]) == 2 and "truemargin-usage:*" in _flat(start["Resource"])


def test_idle_cost_is_what_the_article_says():
    # Alarms $0.10 each, standard resolution. Count what this day adds, nothing else.
    assert len(ops_alarms()) * 0.10 == 0.5
    assert len([d for d in resources(app(), "AWS::CloudWatch::Dashboard")]) == 1
    assert len(report.METRICS) == 13
