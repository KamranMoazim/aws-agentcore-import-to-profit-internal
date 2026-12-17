"""Day 28: one place to watch the business and the agents.

    EventBridge (daily 22:30 UTC) -> ops_kpis Lambda
        reads the ledger, milestones, exceptions and margins through the Data API,
        reads agent spans from aws/spans with Logs Insights (only when Transaction Search is on),
        prices them, stores a cost run in ops.shipment_cost, and
        -> PutMetricData TrueMargin/Ops (13 metrics) + one JSON log line per shipment
    CloudWatch dashboard truemargin-ops: the KPIs, AgentCore runtime metrics, the per-shipment
        table (Logs Insights over the Lambda's log group), the costliest traces (over aws/spans)
    5 alarms -> SNS topic truemargin-ops-alarms

Transaction Search is account-wide (it sends every X-Ray span in the account and region to
CloudWatch Logs), so this stack turns it on only with `-c transaction_search=on`. Without it
the Lambda still publishes the business KPIs and the costs it can count from recorded usage.

Idle cost (no shipments, no agent calls) [confirm against the CloudWatch price list]:
5 standard alarms at $0.10 = $0.50/month; the dashboard is $3.00/month once the account has
more than 3; the custom metrics are billed by the hour they are published in, so 16 metric series
sent once a day come to about $0.20/month; the Lambda and EventBridge stay in the free tier.
"""
from __future__ import annotations

import json
from pathlib import Path

from aws_cdk import ArnFormat, Aws, Duration, Stack
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_xray as xray
from constructs import Construct

from truemargin.ops import cost, report, telemetry

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_NAME = "truemargin-ops"
TOPIC_NAME = "truemargin-ops-alarms"
SCHEDULE = {"minute": "30", "hour": "22"}            # 17:30 in New York, after the day's bills
AGENTCORE_NAMESPACE = "AWS/Bedrock-AgentCore"        # [confirm] metric names on a live runtime
DAY = Duration.days(1)

# name, metric, comparison, threshold, what it means. Daily metrics, so one period is one day.
ALARMS = (
    ("truemargin-ops-landed-cost-jump", "LandedCostJumpMax", "GREATER_THAN_THRESHOLD", 5,
     "A shipment's landed cost moved more than 5 points of FOB between estimate and bills."),
    ("truemargin-ops-fleet-cap", "FleetCapUsedPct", "GREATER_THAN_OR_EQUAL_TO_THRESHOLD", 80,
     "Auto-resolved exceptions used 80% or more of the $1,000 daily fleet cap."),
    ("truemargin-ops-cost-per-shipment", "CostPerShipmentMaxUsd", "GREATER_THAN_THRESHOLD", 3,
     "One shipment cost more than $3 to run through the pipeline and the agents."),
)


def _m(name: str, stat: str = "Maximum", dims: dict | None = None, label: str | None = None,
       labelled: bool = True) -> cw.Metric:
    assert name in report.METRICS, name
    return cw.Metric(namespace=report.NAMESPACE, metric_name=name, statistic=stat, period=DAY,
                     dimensions_map=dims, label=(label or report.METRICS[name].label) if labelled else None)


class OpsDashboard(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn, runtime_names: list[str],
                 alarm_email: str | None = None, transaction_search: bool = False,
                 usage_log_group: str | None = None, suppliers: tuple[str, ...] = ("FSLY", "DGBW", "BWF", "KCB")):
        super().__init__(scope, cid)
        stack = Stack.of(self)
        models = json.loads((ROOT / "config" / "models.json").read_text())
        env = {
            "METRIC_NAMESPACE": report.NAMESPACE,
            "PRICES_JSON": cost.compact_prices(),                # config/ is not in the Lambda bundle
            "RUNTIME_MODELS": json.dumps(cost.agent_models(models), separators=(",", ":")),
            "READ_SPANS": "true" if transaction_search else "false",
            "SPANS_LOG_GROUP": telemetry.SPANS_LOG_GROUP,
            "POLICY_ENFORCED": "true",
        }
        if usage_log_group:
            env["USAGE_LOG_GROUP"] = usage_log_group
        self.kpi_fn = fn("OpsKpis", "ops_kpis", timeout_s=300, memory=512, env=env)

        # ---- permissions ------------------------------------------------------------------------
        self.kpi_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],     # no resource type; scoped by namespace
            conditions={"StringEquals": {"cloudwatch:namespace": report.NAMESPACE}}))
        groups = [telemetry.SPANS_LOG_GROUP] + ([usage_log_group] if usage_log_group else [])
        self.kpi_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["logs:StartQuery"],
            resources=[stack.format_arn(service="logs", resource="log-group", resource_name=f"{g}:*",
                                        arn_format=ArnFormat.COLON_RESOURCE_NAME) for g in groups]))
        self.kpi_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["logs:GetQueryResults"], resources=["*"]))        # the action has no resource type

        events.Rule(self, "Schedule", rule_name="truemargin-ops-kpis",
                    schedule=events.Schedule.cron(**SCHEDULE),
                    targets=[targets.LambdaFunction(self.kpi_fn, retry_attempts=1)])

        # ---- Transaction Search (opt-in, account-wide) ------------------------------------------
        if transaction_search:
            policy = logs.CfnResourcePolicy(
                self, "SpansPolicy", policy_name="truemargin-transaction-search",
                policy_document=json.dumps({
                    "Version": "2012-10-17",
                    "Statement": [{
                        "Sid": "TransactionSearchXRayAccess", "Effect": "Allow",
                        "Principal": {"Service": "xray.amazonaws.com"}, "Action": "logs:PutLogEvents",
                        "Resource": [f"arn:{Aws.PARTITION}:logs:{Aws.REGION}:{Aws.ACCOUNT_ID}:log-group:aws/spans:*",
                                     f"arn:{Aws.PARTITION}:logs:{Aws.REGION}:{Aws.ACCOUNT_ID}"
                                     ":log-group:/aws/application-signals/data:*"],
                        "Condition": {"ArnLike": {"aws:SourceArn": f"arn:{Aws.PARTITION}:xray:{Aws.REGION}:{Aws.ACCOUNT_ID}:*"},
                                      "StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID}},
                    }],
                }))
            search = xray.CfnTransactionSearchConfig(self, "TransactionSearch", indexing_percentage=1)
            search.add_dependency(policy)

        # ---- alarms -> SNS ----------------------------------------------------------------------
        self.topic = sns.Topic(self, "Alarms", topic_name=TOPIC_NAME, enforce_ssl=True)
        if alarm_email:
            self.topic.add_subscription(subs.EmailSubscription(alarm_email))
        self.alarms: list[cw.Alarm] = []
        for name, metric, op, threshold, desc in ALARMS:
            self.alarms.append(cw.Alarm(
                self, metric, alarm_name=name, alarm_description=desc, metric=_m(metric, labelled=False),
                threshold=threshold, comparison_operator=cw.ComparisonOperator[op], evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING))
        self.alarms.append(cw.Alarm(
            self, "KpiErrors", alarm_name="truemargin-ops-kpis-failed",
            alarm_description="The daily KPI run failed: the dashboard shows yesterday's numbers.",
            metric=self.kpi_fn.metric_errors(period=DAY, statistic="Sum"),
            threshold=0, comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD, evaluation_periods=1,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING))
        self.alarms.append(cw.Alarm(
            self, "KpisMissing", alarm_name="truemargin-ops-kpis-missing",
            alarm_description="No KPIs published for two days: the run is not running.",
            metric=_m("OpenExceptionsOver7Days", stat="SampleCount", labelled=False),      # published on every run
            threshold=1, comparison_operator=cw.ComparisonOperator.LESS_THAN_THRESHOLD, evaluation_periods=2,
            treat_missing_data=cw.TreatMissingData.BREACHING))
        for a in self.alarms:
            a.add_alarm_action(cw_actions.SnsAction(self.topic))

        # ---- the dashboard ----------------------------------------------------------------------
        runtimes = " OR ".join(f'"{n}"' for n in runtime_names)

        def agentcore(metric: str, stat: str) -> cw.MathExpression:
            # SEARCH, so a runtime's endpoint dimensions need not be known at synth. [confirm]
            return cw.MathExpression(
                expression=(f"SEARCH('{{{AGENTCORE_NAMESPACE},Name,Resource,Service}} "
                            f"MetricName=\"{metric}\" ({runtimes})', '{stat}', 3600)"),
                label=metric, period=Duration.hours(1))

        kpi_logs = [self.kpi_fn.log_group.log_group_name]
        self.dashboard = cw.Dashboard(self, "Dashboard", dashboard_name=DASHBOARD_NAME,
                                      default_interval=Duration.days(90))
        self.dashboard.add_widgets(cw.TextWidget(width=24, height=3, markdown=(
            "# TrueMargin: one container, end to end\n"
            "Daily at 22:30 UTC. Landed cost is % of FOB value; a jump is the move from estimate to bills. "
            "Days on water run from loaded on board to discharge. Agent cost comes from spans tagged "
            f"`{telemetry.SHIPMENT_ATTR}` and `{telemetry.EXCEPTION_ATTR}`; untagged spend shows as unattributed.")))
        self.dashboard.add_widgets(
            cw.SingleValueWidget(title="Landed cost and voyage", width=8, height=4, metrics=[
                _m("LandedCostPct", "Average"), _m("LandedCostJumpMax"), _m("DaysOnWater"), _m("DaysOverLaneMax")]),
            cw.SingleValueWidget(title="Exceptions and agents", width=8, height=4, metrics=[
                _m("RepeatExceptionTypes"), _m("OpenExceptionsOver7Days"), _m("AutoResolveRate"),
                _m("FleetCapUsedPct")]),
            cw.SingleValueWidget(title="Margin and run cost", width=8, height=4, metrics=[
                _m("MarginMovedPct", "Minimum"), _m("CostPerShipmentUsd", "Average"), _m("CostPerShipmentMaxUsd"),
                _m("AgentCostUnattributedUsd")]),
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(title="Landed cost jump, points of FOB", width=8, height=6,
                           left=[_m("LandedCostJumpMax")],
                           left_annotations=[cw.HorizontalAnnotation(value=5, label="alarm", color="#d62728")]),
            cw.GraphWidget(title="Exceptions per shipment, by supplier", width=8, height=6,
                           left=[_m("ExceptionsPerShipment", dims={"Supplier": s}, label=s) for s in suppliers],
                           left_annotations=[cw.HorizontalAnnotation(value=1.5, label="watch")]),
            cw.GraphWidget(title="Auto-resolve and fleet cap, %", width=8, height=6,
                           left=[_m("AutoResolveRate"), _m("FleetCapUsedPct")],
                           left_annotations=[cw.HorizontalAnnotation(value=80, label="cap alarm", color="#d62728")]),
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(title="Agent runtimes: invocations and errors", width=12, height=6,
                           left=[agentcore("Invocations", "Sum")],
                           right=[agentcore("SystemErrors", "Sum"), agentcore("UserErrors", "Sum"),
                                  agentcore("Throttles", "Sum")]),
            cw.GraphWidget(title="Run cost per shipment, USD", width=12, height=6,
                           left=[_m("CostPerShipmentUsd", "Average"), _m("CostPerShipmentMaxUsd")],
                           right=[_m("AgentCostUnattributedUsd")],
                           left_annotations=[cw.HorizontalAnnotation(value=3, label="alarm", color="#d62728")]),
        )
        self.dashboard.add_widgets(
            cw.LogQueryWidget(title="Shipments: landed cost, days, run cost", width=24, height=7,
                              log_group_names=kpi_logs, query_lines=[
                                  "fields @timestamp, shipmentRef, landedCostEstimatePct, landedCostNowPct, "
                                  "landedCostJumpPoints, landedCostGrade, daysOnWater, daysGrade, runCostUsd, "
                                  "agentCostUsd, costliestException",
                                  f"filter kind = '{report.LOG_KIND}'",
                                  "sort @timestamp desc",
                                  "dedup shipmentRef",
                                  "limit 50"]),
        )
        self.dashboard.add_widgets(
            cw.LogQueryWidget(title="Most token-heavy traces (aws/spans)", width=16, height=7,
                              log_group_names=[telemetry.SPANS_LOG_GROUP], query_lines=[
                                  f"filter ispresent(attributes.{telemetry.INPUT_TOKENS_ATTR})",
                                  f"stats sum(attributes.{telemetry.INPUT_TOKENS_ATTR}) as tokensIn, "
                                  f"sum(attributes.{telemetry.OUTPUT_TOKENS_ATTR}) as tokensOut, count(*) as calls "
                                  "by traceId",
                                  "sort tokensIn desc",
                                  "limit 20"]),
            cw.AlarmStatusWidget(title="Alarms", width=8, height=7, alarms=self.alarms),
        )

