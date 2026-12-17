"""Module 3 (days 11-15): receiving and inventory.

Day 11: EventBridge Scheduler runs the Cin7 poll Lambda every 30 minutes. The Lambda reads
the Cin7 Core account id and application key from one Secrets Manager secret, asks Cin7 for
purchases changed since the last poll, stores each receipt once, and checks it against the
packing lists. A read-only route, GET /receiving/{shipmentRef}, shows the result.

The secret is created with a placeholder; put the real values in with
`aws secretsmanager put-secret-value` (see docs/adr/0011). Until then each poll returns
"not_configured" and calls nothing.

Day 12: the poll puts one "Receipt stored" event per PO it touched on the default
EventBridge bus. A rule sends it to the match Lambda (2 retries within an hour, then an
encrypted dead-letter queue). GET and POST /matches/{poNumber} read or run the match on
demand. See docs/adr/0012.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as event_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_sqs as sqs
from constructs import Construct

POLL_MINUTES = 30
SECRET_NAME = "truemargin/cin7-core"
RECEIPT_SOURCE = "truemargin.receiving"
RECEIPT_DETAIL_TYPE = "Receipt stored"


class Receiving(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 depends_on=None) -> None:
        super().__init__(scope, cid)

        # One secret, JSON: {"account_id": "...", "application_key": "..."}. The generated value
        # only fills the key until a person replaces both with the Cin7 trial's API credentials.
        self.secret = sm.Secret(
            self, "Cin7Credentials", secret_name=SECRET_NAME,
            description="Cin7 Core API: account id and application key (header auth)",
            generate_secret_string=sm.SecretStringGenerator(
                secret_string_template='{"account_id": "REPLACE_ME"}', generate_string_key="application_key",
                exclude_punctuation=True),
            removal_policy=RemovalPolicy.DESTROY)

        self.poll = fn("Cin7Poll", "cin7_poll", timeout_s=300, memory=256,
                       env={"CIN7_SECRET_ARN": self.secret.secret_arn})
        self.secret.grant_read(self.poll)

        # Its own role, so a second schedule (day 6's Terminal49 poll) never shares this one's rights.
        stack = Stack.of(self)
        self.schedule_role = iam.Role(
            self, "Cin7PollScheduleRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com", conditions={"StringEquals": {
                "aws:SourceAccount": stack.account,
                "aws:SourceArn": f"arn:aws:scheduler:{stack.region}:{stack.account}:schedule/default/truemargin-cin7-poll"}}),
            description="EventBridge Scheduler: invoke the Cin7 poll Lambda, nothing else")
        self.schedule = scheduler.Schedule(
            self, "Cin7PollSchedule", schedule_name="truemargin-cin7-poll",
            description="Poll Cin7 Core for warehouse receipts",
            schedule=scheduler.ScheduleExpression.rate(Duration.minutes(POLL_MINUTES)),
            target=targets.LambdaInvoke(self.poll, role=self.schedule_role, retry_attempts=2,
                                        max_event_age=Duration.minutes(20),
                                        input=scheduler.ScheduleTargetInput.from_object({"source": "schedule"})))

        self.api_fn = fn("ReceivingApi", "receiving_api", timeout_s=30)
        api.add_routes(path="/receiving/{shipmentRef}", methods=[apigw.HttpMethod.GET],
                       integration=integ.HttpLambdaIntegration("ReceivingIntegration", self.api_fn))
        # Day 12: a stored receipt starts the three-way match for its PO.
        self.poll.add_environment("EVENT_BUS_NAME", "default")
        bus_arn = f"arn:aws:events:{stack.region}:{stack.account}:event-bus/default"
        self.poll.add_to_role_policy(iam.PolicyStatement(
            actions=["events:PutEvents"], resources=[bus_arn],
            conditions={"StringEquals": {"events:source": RECEIPT_SOURCE}}))
        self.match_fn = fn("MatchOnReceipt", "match", timeout_s=60, handler="handler.on_receipt",
                           name="match-on-receipt")
        self.match_dlq = sqs.Queue(
            self, "MatchDeadLetters", queue_name="truemargin-match-dlq",
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            retention_period=Duration.days(14), removal_policy=RemovalPolicy.DESTROY)
        self.receipt_rule = events.Rule(
            self, "ReceiptStoredRule", rule_name="truemargin-receipt-stored",
            description="A receipt was stored: run the three-way match for its PO",
            event_pattern=events.EventPattern(source=[RECEIPT_SOURCE], detail_type=[RECEIPT_DETAIL_TYPE]),
            targets=[event_targets.LambdaFunction(
                self.match_fn, retry_attempts=2, max_event_age=Duration.hours(1),
                dead_letter_queue=self.match_dlq)])

        self.match_api = fn("MatchApi", "match", timeout_s=30, handler="handler.api", name="match-api")
        match_int = integ.HttpLambdaIntegration("MatchIntegration", self.match_api)
        api.add_routes(path="/matches/{poNumber}", methods=[apigw.HttpMethod.GET, apigw.HttpMethod.POST],
                       integration=match_int)

        if depends_on is not None:
            for f in (self.poll, self.api_fn, self.match_fn, self.match_api):
                f.node.add_dependency(depends_on)
