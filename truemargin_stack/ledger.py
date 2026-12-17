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

Day 19 adds Shopify sales. Shopify delivers webhooks to an EventBridge partner event source;
the stack creates the event bus for it (the bus takes the partner source's name) only when
the cdk context value `shopify_event_source` is set, because the source exists only after the
Shopify app is pointed at this AWS account. A rule on that bus, and one on the default bus for
receipts and bills, feed the sales queue: orders, refunds, cost layers and the true-up.

Day 20 sends a daily summary journal to QuickBooks Online. One Lambda on an hourly schedule,
concurrency one, writes an outbox in Aurora and calls QuickBooks from outside the VPC. Its
secret holds the OAuth2 app keys and the refresh token, which the Lambda writes back when
Intuit rotates it. It can create journal entries and read; it pays no one.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import CustomResource, Duration, RemovalPolicy, SecretValue, Stack, TimeZone
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as sched_targets
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from db import sales_repo
from integrations.shopify_events import events as shopify
from truemargin import posting

POSTING_TIMEOUT_S = 30
POSTING_TRIES = 20          # an out-of-order event waits up to ~1 hour (20 x 3 minutes)
FX_RATES_CRON = {"minute": "0", "hour": "17", "week_day": "MON-FRI"}     # after the ECB's ~16:00 CET fixing
FX_REVALUE_CRON = {"minute": "0", "hour": "6", "day": "1"}               # the month that just ended
SALES_TIMEOUT_S = 30
SALES_FROM_TRUEMARGIN = sorted({"Goods Received", *sales_repo.TRUE_UP_TYPES})
QBO_SECRET_NAME = "truemargin/quickbooks"
QBO_SYNC_TIMEOUT_S = 120
QBO_SYNC_EVERY = Duration.hours(1)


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

        # Day 19: Shopify orders and the landed cost true-up.
        self.sales_dlq = sqs.Queue(self, "SalesDlq", queue_name="truemargin-sales-dlq",
                                   encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
                                   retention_period=Duration.days(14))
        self.sales_queue = sqs.Queue(
            self, "SalesQueue", queue_name="truemargin-sales",
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            visibility_timeout=Duration.seconds(SALES_TIMEOUT_S * 6),
            dead_letter_queue=sqs.DeadLetterQueue(queue=self.sales_dlq, max_receive_count=POSTING_TRIES))
        self.sales_rule = events.Rule(
            self, "SalesRule", rule_name="truemargin-sales",
            description="Receipts and bills the sales side needs, after the posting Lambda books them",
            event_pattern=events.EventPattern(source=[posting.SOURCE], detail_type=SALES_FROM_TRUEMARGIN),
            targets=[targets.SqsQueue(self.sales_queue)])
        accept_test = str(self.node.try_get_context("shopify_accept_test_orders") or "false").lower()
        self.sales_fn = fn("Sales", "sales", timeout_s=SALES_TIMEOUT_S,
                           env={"ACCEPT_TEST_ORDERS": "true" if accept_test == "true" else "false"})
        self.sales_fn.node.add_dependency(schema)
        self.sales_fn.add_event_source(sources.SqsEventSource(
            self.sales_queue, batch_size=1, report_batch_item_failures=True))
        self.shopify_bus: events.CfnEventBus | None = None
        source_name = self.node.try_get_context("shopify_event_source")
        if source_name:
            if not str(source_name).startswith(shopify.PARTNER_PREFIX):
                raise ValueError(f"shopify_event_source must start with {shopify.PARTNER_PREFIX}")
            self.shopify_bus = events.CfnEventBus(self, "ShopifyBus", name=source_name,
                                                  event_source_name=source_name)
            events.CfnRule(
                self, "ShopifyOrdersRule", name="truemargin-shopify-sales", event_bus_name=self.shopify_bus.ref,
                description="Shopify orders and refunds to the sales queue",
                event_pattern={"source": [{"prefix": shopify.PARTNER_PREFIX}], "detail-type": [shopify.DETAIL_TYPE],
                               "detail": {"metadata": {"X-Shopify-Topic": list(shopify.TOPICS)}}},
                targets=[events.CfnRule.TargetProperty(id="SalesQueue", arn=self.sales_queue.queue_arn)])
            self.sales_queue.add_to_resource_policy(iam.PolicyStatement(
                principals=[iam.ServicePrincipal("events.amazonaws.com")], actions=["sqs:SendMessage"],
                resources=[self.sales_queue.queue_arn],
                conditions={"ArnEquals": {"aws:SourceArn": Stack.of(self).format_arn(
                    service="events", resource="rule", resource_name=f"{source_name}/truemargin-shopify-sales")}}))

        # Day 20: the daily journal to QuickBooks Online, through an outbox.
        # One secret: {"client_id", "client_secret", "realm_id", "refresh_token", "environment"}. The sync
        # writes it back each time Intuit rotates the refresh token, so it can read and put, nothing else.
        self.qbo_secret = sm.Secret(
            self, "QuickBooksSecret", secret_name=QBO_SECRET_NAME,
            description="QuickBooks Online OAuth2 app keys, company (realm) id and the rotating refresh token",
            secret_object_value={k: SecretValue.unsafe_plain_text(v) for k, v in {
                "client_id": "REPLACE_ME", "client_secret": "REPLACE_ME", "realm_id": "REPLACE_ME",
                "refresh_token": "REPLACE_ME", "environment": "sandbox"}.items()},
            removal_policy=RemovalPolicy.DESTROY)
        self.qbo_sync_fn = fn("QboSync", "qbo_sync", timeout_s=QBO_SYNC_TIMEOUT_S,
                              env={"QBO_SECRET_ARN": self.qbo_secret.secret_arn})
        self.qbo_sync_fn.node.add_dependency(schema)
        # one run at a time: two runs refreshing the same rotating token would lock each other out
        self.qbo_sync_fn.node.default_child.add_property_override("ReservedConcurrentExecutions", 1)
        self.qbo_secret.grant_read(self.qbo_sync_fn)
        self.qbo_sync_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["secretsmanager:PutSecretValue"], resources=[self.qbo_secret.secret_arn]))
        self.qbo_sync_schedule = self._schedule(
            "QboSync", "truemargin-qbo-sync", "Summarize the books per day and send the journals to QuickBooks",
            scheduler.ScheduleExpression.rate(QBO_SYNC_EVERY), self.qbo_sync_fn)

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
