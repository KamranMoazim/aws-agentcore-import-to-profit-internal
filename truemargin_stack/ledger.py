"""Module 4: the books.

Day 16 adds the ledger API (manual journal entries, reversals, the trial balance) on the same
IAM-authorized HTTP API as the PO and shipment routes. The ledger itself is tables and triggers
in Aurora, created by the migration custom resource, so the stack only adds the Lambda.

Day 17 posts entries from business events. Producers put events with source "truemargin" on
the default bus; a rule sends the types that have a posting rule to an SQS queue, and the
posting Lambda takes them one at a time. A queue (not a direct Lambda target) because an event
can arrive before the one it depends on and must wait minutes or hours, not two quick retries.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import CustomResource, Duration
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from truemargin import posting

POSTING_TIMEOUT_S = 30
POSTING_TRIES = 20          # an out-of-order event waits up to ~1 hour (20 x 3 minutes)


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
