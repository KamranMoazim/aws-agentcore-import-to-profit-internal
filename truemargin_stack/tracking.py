"""Day 6: containers, bills of lading and milestones.

One Step Functions Standard execution per container, for the whole journey (weeks). Each main
milestone is a ``waitForTaskToken`` step: the container_flow Lambda stores the token, and
whichever comes first, the event that proves the milestone or the wait that finds it already
proven, sends it back. A wait that runs out raises an "overdue" flag and waits again, a few
times, then gives up loudly.

Events come in two ways that end in the same code: Terminal49 webhooks (paid plans) on an
unauthenticated route checked by HMAC, and a scheduled poll (the free plan has no webhooks).
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import ArnFormat, Duration, RemovalPolicy, SecretValue, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

from truemargin.logistics.milestones import Milestone

STATE_MACHINE_NAME = "truemargin-container-journey"
EVENT_SOURCE = "truemargin.logistics"
POLL_EVERY = Duration.hours(2)

# How long to wait for each milestone before raising "overdue", and how many times to look again.
WAITS: dict[Milestone, tuple[Duration, int]] = {
    Milestone.LOADED: (Duration.days(14), 4),       # from the moment tracking starts
    Milestone.DEPARTED: (Duration.days(3), 3),
    Milestone.ARRIVED: (Duration.days(21), 4),       # a long leg; ETA changes are day 7's job
    Milestone.DISCHARGED: (Duration.days(3), 3),
    Milestone.FULL_OUT: (Duration.days(7), 4),       # demurrage runs while this waits
    Milestone.EMPTY_IN: (Duration.days(10), 4),      # detention runs while this waits
}


class Tracking(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function],
                 api: apigw.HttpApi) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        machine_arn = stack.format_arn(service="states", resource="stateMachine", resource_name=STATE_MACHINE_NAME,
                                       arn_format=ArnFormat.COLON_RESOURCE_NAME)

        # Placeholder values: set the real ones with put-secret-value before turning tracking on.
        self.secret = secretsmanager.Secret(
            self, "Terminal49Secret", secret_name="truemargin/terminal49",
            description="Terminal49 API key and webhook secret for container tracking",
            secret_object_value={"api_key": SecretValue.unsafe_plain_text(""),
                                 "webhook_secret": SecretValue.unsafe_plain_text("")},
            removal_policy=RemovalPolicy.DESTROY)
        env = {"T49_SECRET_ARN": self.secret.secret_arn, "STATE_MACHINE_ARN": machine_arn}

        self.flow = fn("ContainerFlow", "container_flow", timeout_s=30, env={"STATE_MACHINE_ARN": machine_arn})
        self.webhook = fn("Terminal49Webhook", "t49_webhook", timeout_s=30, name="t49-webhook", env=env)
        self.poll = fn("Terminal49Poll", "t49_poll", timeout_s=300, name="t49-poll", env=env)
        self.api_fn = fn("TrackingApi", "tracking_api", timeout_s=30, env=env)
        for f in (self.webhook, self.poll, self.api_fn):
            self.secret.grant_read(f)
        # The ARN is built from the name, so these grants don't make the state machine and its
        # own Lambda depend on each other.
        for f in (self.flow, self.webhook, self.poll):
            f.add_to_role_policy(iam.PolicyStatement(
                actions=["states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"],
                resources=[machine_arn]))
        for f in (self.webhook, self.poll, self.api_fn):
            f.add_to_role_policy(iam.PolicyStatement(actions=["states:StartExecution"], resources=[machine_arn]))

        # ---- the workflow ---------------------------------------------------------------------
        default_bus = events.EventBus.from_event_bus_name(self, "DefaultBus", "default")
        chain: sfn.INextable | None = None
        start: sfn.IChainable | None = None
        give_up = sfn.Fail(self, "MilestoneNeverCame", error="MilestoneNeverCame",
                           cause="A milestone stayed overdue after every check; see the tracking flags")

        def step(state: sfn.IChainable):
            nonlocal chain, start
            if chain is None:
                start = state
            else:
                chain.next(state)
            chain = state

        for m, (timeout, checks) in WAITS.items():
            wait = tasks.LambdaInvoke(
                self, f"Wait {m.value}", lambda_function=self.flow,
                integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
                payload=sfn.TaskInput.from_object({
                    "action": "wait", "milestone": m.value, "token": sfn.JsonPath.task_token,
                    "containerId": sfn.JsonPath.number_at("$.containerId")}),
                task_timeout=sfn.Timeout.duration(timeout), result_path=f"$.reached.{m.value}")
            overdue = tasks.LambdaInvoke(
                self, f"Overdue {m.value}", lambda_function=self.flow, payload_response_only=True,
                payload=sfn.TaskInput.from_object({
                    "action": "overdue", "milestone": m.value, "waitedSeconds": int(timeout.to_seconds()),
                    "containerId": sfn.JsonPath.number_at("$.containerId")}),
                result_path="$.overdue")
            again = sfn.Choice(self, f"Check {m.value} again?")
            again.when(sfn.Condition.number_greater_than_equals("$.overdue.attempts", checks), give_up)
            again.otherwise(wait)
            wait.add_catch(overdue, errors=["States.Timeout"], result_path="$.timeout")
            overdue.next(again)
            step(wait)
            if m == Milestone.LOADED:
                # Under FOB the goods are the importer's from here (day 17 books it).
                step(tasks.EventBridgePutEvents(self, "Announce loaded", entries=[
                    tasks.EventBridgePutEventsEntry(
                        event_bus=default_bus, source=EVENT_SOURCE, detail_type="ContainerLoaded",
                        detail=sfn.TaskInput.from_json_path_at("$.reached.vessel_loaded"))],
                    result_path=sfn.JsonPath.DISCARD))
            if m in (Milestone.FULL_OUT, Milestone.EMPTY_IN):
                name = "Demurrage so far" if m == Milestone.FULL_OUT else "Close out"
                step(tasks.LambdaInvoke(
                    self, name, lambda_function=self.flow, payload_response_only=True,
                    payload=sfn.TaskInput.from_object({"action": "close_out",
                                                       "containerId": sfn.JsonPath.number_at("$.containerId")}),
                    result_path="$.freeTime"))
            if m == Milestone.EMPTY_IN:
                # The box is done: day 9 keeps its demurrage and detention as accrued cost.
                step(tasks.EventBridgePutEvents(self, "Announce closed out", entries=[
                    tasks.EventBridgePutEventsEntry(
                        event_bus=default_bus, source=EVENT_SOURCE, detail_type="ContainerClosedOut",
                        detail=sfn.TaskInput.from_json_path_at("$.freeTime"))],
                    result_path=sfn.JsonPath.DISCARD))
        step(sfn.Succeed(self, "Journey done"))

        self.state_machine = sfn.StateMachine(
            self, "Journey", state_machine_name=STATE_MACHINE_NAME,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_chainable(start),
            timeout=Duration.days(180), tracing_enabled=True,
            logs=sfn.LogOptions(destination=logs.LogGroup(self, "JourneyLogs", retention=logs.RetentionDays.ONE_WEEK,
                                                          removal_policy=RemovalPolicy.DESTROY),
                                level=sfn.LogLevel.ERROR))

        # ---- how events arrive ------------------------------------------------------------
        hook = integ.HttpLambdaIntegration("Terminal49WebhookIntegration", self.webhook)
        api.add_routes(path="/webhooks/terminal49", methods=[apigw.HttpMethod.POST], integration=hook,
                       authorizer=apigw.HttpNoneAuthorizer())
        tracking = integ.HttpLambdaIntegration("TrackingIntegration", self.api_fn)
        api.add_routes(path="/shipments/{shipmentRef}/bills", methods=[apigw.HttpMethod.PUT], integration=tracking)
        api.add_routes(path="/shipments/{shipmentRef}/containers", methods=[apigw.HttpMethod.POST],
                       integration=tracking)
        api.add_routes(path="/shipments/{shipmentRef}/tracking", methods=[apigw.HttpMethod.GET],
                       integration=tracking)

        self.schedule = scheduler.Schedule(
            self, "PollSchedule", schedule_name="truemargin-t49-poll",
            schedule=scheduler.ScheduleExpression.rate(POLL_EVERY),
            target=scheduler_targets.LambdaInvoke(self.poll),
            description="Poll Terminal49 for container events (free plan: no webhooks)")

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.flow, self.webhook, self.poll, self.api_fn]
