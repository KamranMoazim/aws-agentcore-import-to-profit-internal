"""Day 8: duty, estimated at departure and checked against the broker's entry summary.

- truemargin-duty-estimate runs on day 6's "ContainerLoaded" and prices the shipment's lines
  for the expected entry date (once per shipment; the database refuses a second departure estimate).
- truemargin-hts-sync refreshes the General rates of the HTS numbers our SKUs use from the
  USITC HTS REST API, weekly, on EventBridge Scheduler.
- truemargin-duty-api classifies SKUs (who did it is the signed caller), prices a shipment on
  request and shows estimate, entry summary and differences.
- The broker's CBP Form 7501 comes in through the day 2 document pipeline; when it checks out,
  doc-normalize announces "Entry Summary Filed" for the books (day 17).
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import Duration, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from constructs import Construct

from db.duty_repo import ENTRY_SUMMARY_FILED, EVENT_SOURCE
from truemargin_stack.tracking import EVENT_SOURCE as LOGISTICS_SOURCE

LOADED = "ContainerLoaded"
SYNC_EVERY = Duration.days(7)


class Duty(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 normalize: lambda_.Function) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)

        self.estimate_fn = fn("DutyEstimate", "duty_estimate", timeout_s=60)
        self.sync_fn = fn("HtsSync", "hts_sync", timeout_s=300)
        self.api_fn = fn("DutyApi", "duty_api", timeout_s=30)

        self.rule = events.Rule(
            self, "ContainerLoaded", rule_name="truemargin-duty-at-departure",
            description="A container is on the ship: estimate the shipment's duty for its entry date",
            event_pattern=events.EventPattern(source=[LOGISTICS_SOURCE], detail_type=[LOADED]),
            targets=[targets.LambdaFunction(self.estimate_fn, retry_attempts=2)])

        self.schedule = scheduler.Schedule(
            self, "HtsSyncSchedule", schedule_name="truemargin-hts-sync",
            schedule=scheduler.ScheduleExpression.rate(SYNC_EVERY),
            target=scheduler_targets.LambdaInvoke(self.sync_fn),
            description="Refresh the General rates of the HTS numbers our SKUs are classified under")

        # The document pipeline's normalizer may announce one thing: a checked entry summary.
        normalize.add_to_role_policy(iam.PolicyStatement(
            actions=["events:PutEvents"],
            resources=[f"arn:aws:events:{stack.region}:{stack.account}:event-bus/default"],
            conditions={"StringEquals": {"events:source": EVENT_SOURCE, "events:detail-type": ENTRY_SUMMARY_FILED}}))

        duty = integ.HttpLambdaIntegration("DutyIntegration", self.api_fn)
        api.add_routes(path="/shipments/{shipmentRef}/duty", methods=[apigw.HttpMethod.GET], integration=duty)
        api.add_routes(path="/shipments/{shipmentRef}/duty-estimates", methods=[apigw.HttpMethod.POST],
                       integration=duty)
        api.add_routes(path="/skus/{sku}/hts", methods=[apigw.HttpMethod.PUT], integration=duty)

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.estimate_fn, self.sync_fn, self.api_fn]
