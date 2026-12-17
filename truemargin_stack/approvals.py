"""Day 24: what the approver sees, and the workflow that waits for them.

    triage-propose (day 22) ──start──> Step Functions: truemargin-exception-approval (Standard)
        Wait for a person ── waitForTaskToken ── approval_flow stores the token, exception -> awaiting_approval
            │  (no decision in 3 days: say so on the exception, and wait again)
            ├─ approve / edit ──> EventBridge "ExceptionApproved" ──> done
            ├─ reject ─────────> done (the exception is open again)
            └─ escalate ───────> wait again, for the controller

    Inbox ── GET/POST /exceptions/{id}/approval ──> approvals_api
        writes the decision record, the approval and the exception's transition in one transaction,
        then sends the task token back

The approval backend can resume task tokens and read the documents it links to. It cannot start a
workflow, change its own rules, or touch a payment (PLAN.md's "who may do what").
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import ArnFormat, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

STATE_MACHINE_NAME = "truemargin-exception-approval"
EVENT_SOURCE = "truemargin.approvals"
WAIT = Duration.days(3)
TOKEN_ACTIONS = ("states:SendTaskSuccess",)


class Approvals(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 documents: s3.IBucket, proposer: lambda_.Function) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        self.machine_arn = stack.format_arn(service="states", resource="stateMachine",
                                            resource_name=STATE_MACHINE_NAME,
                                            arn_format=ArnFormat.COLON_RESOURCE_NAME)

        self.flow_fn = fn("ApprovalFlow", "approval_flow", timeout_s=30, name="approval-flow")
        self.api_fn = fn("ApprovalsApi", "approvals_api", timeout_s=30, name="approvals-api",
                         env={"DOCUMENT_BUCKET": documents.bucket_name})
        # Both hand a decision back; the flow does it when the workflow asks again after a lost send.
        for f in (self.flow_fn, self.api_fn):
            f.add_to_role_policy(iam.PolicyStatement(actions=list(TOKEN_ACTIONS), resources=[self.machine_arn]))
        # The packet links to the documents a proposal cites: read-only, and only the stored originals.
        documents.grant_read(self.api_fn, "documents/*")

        # The proposal tool starts the workflow; it can start nothing else and resume nothing.
        proposer.add_environment("APPROVAL_STATE_MACHINE_ARN", self.machine_arn)
        proposer.add_to_role_policy(iam.PolicyStatement(actions=["states:StartExecution"],
                                                        resources=[self.machine_arn]))

        # ---- the workflow --------------------------------------------------------------------------
        wait = tasks.LambdaInvoke(
            self, "Wait for a person", lambda_function=self.flow_fn,
            integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
            payload=sfn.TaskInput.from_object({
                "action": "request", "token": sfn.JsonPath.task_token,
                "exceptionId": sfn.JsonPath.number_at("$.exceptionId"),
                "proposalRecordId": sfn.JsonPath.number_at("$.proposalRecordId"),
                "executionName": sfn.JsonPath.string_at("$.executionName"),
                "route": sfn.JsonPath.object_at("$.route")}),
            task_timeout=sfn.Timeout.duration(WAIT), result_path="$.decision")
        overdue = tasks.LambdaInvoke(
            self, "Say it is overdue", lambda_function=self.flow_fn, payload_response_only=True,
            payload=sfn.TaskInput.from_object({"action": "overdue", "waitedDays": int(WAIT.to_days()),
                                               "exceptionId": sfn.JsonPath.number_at("$.exceptionId")}),
            result_path=sfn.JsonPath.DISCARD)
        wait.add_catch(overdue, errors=["States.Timeout"], result_path="$.timeout")
        overdue.next(wait)

        default_bus = events.EventBus.from_event_bus_name(self, "DefaultBus", "default")
        announce = tasks.EventBridgePutEvents(
            self, "Announce the approval", entries=[tasks.EventBridgePutEventsEntry(
                event_bus=default_bus, source=EVENT_SOURCE, detail_type="ExceptionApproved",
                detail=sfn.TaskInput.from_object({
                    "exceptionId": sfn.JsonPath.number_at("$.exceptionId"),
                    "decision": sfn.JsonPath.object_at("$.decision")}))],
            result_path=sfn.JsonPath.DISCARD)
        to_controller = sfn.Pass(
            self, "Hand it to the controller", result_path="$.route",
            parameters={"requiredRole": "controller", "requestedBy.$": "$.decision.requestedBy",
                        "escalatedFrom.$": "$.decision.approvalId"})
        to_controller.next(wait)

        decided = sfn.Choice(self, "What did the person decide?")
        decided.when(sfn.Condition.string_equals("$.decision.decision", "approve"), announce)
        decided.when(sfn.Condition.string_equals("$.decision.decision", "edit"), announce)
        decided.when(sfn.Condition.string_equals("$.decision.decision", "escalate"), to_controller)
        decided.when(sfn.Condition.string_equals("$.decision.decision", "reject"),
                     sfn.Succeed(self, "Rejected: back to the owner"))
        decided.otherwise(sfn.Succeed(self, "Nothing left to approve"))
        announce.next(sfn.Succeed(self, "Approved"))

        start = sfn.Pass(self, "Start with the owner", result_path="$.route",
                         result=sfn.Result.from_object({"requiredRole": None, "requestedBy": "agent:triage",
                                                        "escalatedFrom": None}))     # nulls drop out of the ASL; the Lambda reads .get()
        start.next(wait)
        wait.next(decided)

        self.state_machine = sfn.StateMachine(
            self, "Workflow", state_machine_name=STATE_MACHINE_NAME,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_chainable(start),
            timeout=Duration.days(90), tracing_enabled=True,
            logs=sfn.LogOptions(destination=logs.LogGroup(self, "WorkflowLogs", retention=logs.RetentionDays.ONE_WEEK,
                                                          removal_policy=RemovalPolicy.DESTROY),
                                level=sfn.LogLevel.ERROR))

        integration = integ.HttpLambdaIntegration("ApprovalsIntegration", self.api_fn)
        api.add_routes(path="/exceptions/{id}/approval", methods=[apigw.HttpMethod.GET, apigw.HttpMethod.POST],
                       integration=integration)

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.flow_fn, self.api_fn]
