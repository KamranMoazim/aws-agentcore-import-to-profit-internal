"""Module 3 (days 11-15): receiving and inventory.

Day 11: EventBridge Scheduler runs the Cin7 poll Lambda every 30 minutes. The Lambda reads
the Cin7 Core account id and application key from one Secrets Manager secret, asks Cin7 for
purchases changed since the last poll, stores each receipt once, and checks it against the
packing lists. A read-only route, GET /receiving/{shipmentRef}, shows the result.

The secret is created with a placeholder; put the real values in with
`aws secretsmanager put-secret-value` (see docs/adr/0011). Until then each poll returns
"not_configured" and calls nothing.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_secretsmanager as sm
from constructs import Construct

POLL_MINUTES = 30
SECRET_NAME = "truemargin/cin7-core"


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
        if depends_on is not None:
            for f in (self.poll, self.api_fn):
                f.node.add_dependency(depends_on)
