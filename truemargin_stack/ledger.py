"""Module 4: the books.

Day 16 adds the ledger API (manual journal entries, reversals, the trial balance) on the same
IAM-authorized HTTP API as the PO and shipment routes. The ledger itself is tables and triggers
in Aurora, created by the migration custom resource, so the stack only adds the Lambda.

Day 17 posts entries from business events. Producers put events with source "truemargin" on
the default bus; a rule sends the types that have a posting rule to an SQS queue, and the
posting Lambda takes them one at a time. A queue (not a direct Lambda target) because an event
can arrive before the one it depends on and must wait minutes or hours, not two quick retries.

Day 18 adds exchange rates and month-end revaluation: two Lambdas on EventBridge Scheduler,
each schedule with its own role. The rates Lambda calls Frankfurter (public, no key) from
outside the VPC; neither Lambda can pay or send anything.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import CustomResource, Duration, Stack, TimeZone
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as sched_targets
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from truemargin import posting

POSTING_TIMEOUT_S = 30
POSTING_TRIES = 20          # an out-of-order event waits up to ~1 hour (20 x 3 minutes)
FX_RATES_CRON = {"minute": "0", "hour": "17", "week_day": "MON-FRI"}     # after the ECB's ~16:00 CET fixing
FX_REVALUE_CRON = {"minute": "0", "hour": "6", "day": "1"}               # the month that just ended


class Books(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function],
                 api: apigw.HttpApi, schema: CustomResource) -> None:
        super().__init__(scope, cid)
        self.api_fn = fn("LedgerApi", "ledger_api", timeout_s=30)
        self.api_fn.node.add_dependency(schema)
        ledger_int = integ.HttpLambdaIntegration("LedgerIntegration", self.api_fn)
        api.add_routes(path="/journal-entries", methods=[apigw.HttpMethod.POST], integration=ledger_int)
        api.add_routes(path="/journal-entries/{entryId}", methods=[apigw.HttpMethod.GET], integration=ledger_int)
        api.add_routes(path="/journal-entries/{entryId}/reversals", methods=[apigw.HttpMethod.POST],
                       integration=ledger_int)
        api.add_routes(path="/trial-balance", methods=[apigw.HttpMethod.GET], integration=ledger_int)

        # Day 17: business events become journal entries.
        self.posting_dlq = sqs.Queue(self, "PostingDlq", queue_name="truemargin-posting-dlq",
                                     encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
                                     retention_period=Duration.days(14))
        self.posting_queue = sqs.Queue(
            self, "PostingQueue", queue_name="truemargin-posting",
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            visibility_timeout=Duration.seconds(POSTING_TIMEOUT_S * 6),
            dead_letter_queue=sqs.DeadLetterQueue(queue=self.posting_dlq, max_receive_count=POSTING_TRIES))
        self.posting_rule = events.Rule(
            self, "PostingRule", rule_name="truemargin-posting",
            event_pattern=events.EventPattern(source=[posting.SOURCE], detail_type=sorted(posting.RULES)),
            targets=[targets.SqsQueue(self.posting_queue)])
        self.posting_fn = fn("Posting", "posting", timeout_s=POSTING_TIMEOUT_S)
        self.posting_fn.node.add_dependency(schema)
        self.posting_fn.add_event_source(sources.SqsEventSource(
            self.posting_queue, batch_size=1, report_batch_item_failures=True))

        # Day 18: ECB rates every weekday, and the month-end revaluation of yuan payables.
        self.fx_rates_fn = fn("FxRates", "fx_rates", timeout_s=60)
        self.fx_revalue_fn = fn("FxRevalue", "fx_revalue", timeout_s=60)
        for f in (self.fx_rates_fn, self.fx_revalue_fn):
            f.node.add_dependency(schema)
        self.fx_rates_schedule = self._schedule(
            "FxRates", "truemargin-fx-rates", "Fetch ECB USD/CNY reference rates from Frankfurter",
            scheduler.ScheduleExpression.cron(**FX_RATES_CRON, time_zone=TimeZone.ETC_UTC), self.fx_rates_fn)
        self.fx_revalue_schedule = self._schedule(
            "FxRevalue", "truemargin-fx-revalue", "Revalue open yuan payables at the month end",
            scheduler.ScheduleExpression.cron(**FX_REVALUE_CRON, time_zone=TimeZone.AMERICA_NEW_YORK),
            self.fx_revalue_fn)

    def _schedule(self, cid: str, name: str, description: str, expression: scheduler.ScheduleExpression,
                  target: lambda_.Function) -> scheduler.Schedule:
        """A schedule with its own role, which can invoke this one Lambda and nothing else."""
        stack = Stack.of(self)
        role = iam.Role(
            self, f"{cid}ScheduleRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com", conditions={"StringEquals": {
                "aws:SourceAccount": stack.account,
                "aws:SourceArn": f"arn:aws:scheduler:{stack.region}:{stack.account}:schedule/default/{name}"}}),
            description=f"EventBridge Scheduler: invoke {name}, nothing else")
        return scheduler.Schedule(
            self, f"{cid}Schedule", schedule_name=name, description=description, schedule=expression,
            target=sched_targets.LambdaInvoke(target, role=role, retry_attempts=2, max_event_age=Duration.hours(2),
                                              input=scheduler.ScheduleTargetInput.from_object({"source": "schedule"})))
