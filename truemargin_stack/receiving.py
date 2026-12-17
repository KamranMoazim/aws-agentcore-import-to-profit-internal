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

Day 13: a short the factory owes us becomes a debit note. After each match the match
Lambdas start the `truemargin-debit-note` workflow (Step Functions Standard) per short
outside tolerance. The workflow drafts the note (PDF in its own bucket, by hash), then waits
with a task token for a person, up to 7 days, escalating to the controller twice before it
gives up. A person decides through POST /debit-notes/{noteNumber}/decision (IAM auth); only
that route's Lambda can send the token back. Then the workflow settles the credit and puts
the result on the default bus for the ledger. The match Lambdas also put the shipment's
"Goods Received" event once. See docs/adr/0013.

Day 14: inventory at weighted average cost. The `truemargin-wac` Lambda has its own rule on
"Receipt stored" (it values the PO's new receipts at their landed cost) and a second on the
ledger's "Freight Billed" and "Entry Summary Filed" (it trues up the shipment's layers), both
with 2 retries within an hour and their own encrypted dead-letter queue. The average is
computed in Postgres under a row lock per SKU. GET /inventory/{sku}/cost reads it. See
docs/adr/0014.

Day 15: a second schedule (its own role, 23:30 New York every night, 2 retries, then an
encrypted dead-letter queue) runs `truemargin-stock-recon`: it reads Cin7 stock on hand for
Oakline's locations with the same secret, stores the count, compares it with the book and raises
the differences that survive a day as stock_difference exceptions. GET
/inventory/reconciliation/{date} and GET /inventory/{sku}/reorder read the result. See
docs/adr/0015.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import ArnFormat, Duration, RemovalPolicy, Stack, TimeZone
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as event_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

POLL_MINUTES = 30
SECRET_NAME = "truemargin/cin7-core"
RECEIPT_SOURCE = "truemargin.receiving"
RECEIPT_DETAIL_TYPE = "Receipt stored"
DEBIT_NOTE_MACHINE = "truemargin-debit-note"
LEDGER_SOURCE = "truemargin"                     # what day 17's posting rule listens to
DECISION_WAIT = Duration.days(7)
MAX_ESCALATIONS = 2                              # then the workflow fails loudly; the exception stays open
REJECTED_ERROR = "DebitNoteRejected"
COST_BILLS = ["Freight Billed", "Entry Summary Filed"]   # day 17's ledger events that change a landed cost
STOCK_RECON_SCHEDULE = "truemargin-stock-recon"
STOCK_RECON_AT = {"hour": "23", "minute": "30"}          # New York: after the warehouse's last shipment
STOCK_LOCATIONS = ["Harborview 3PL - Newark", "Harborview 3PL - Elizabeth overflow"]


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

        self._debit_notes(stack, fn, api)
        self._wac(fn, api)
        self._stock_recon(stack, fn, api)

        if depends_on is not None:
            for f in (self.poll, self.api_fn, self.match_fn, self.match_api, self.note_fn, self.note_api,
                      self.wac_fn, self.wac_api, self.recon_fn, self.recon_api):
                f.node.add_dependency(depends_on)

    def _wac(self, fn: Callable[..., lambda_.Function], api: apigw.HttpApi) -> None:
        """Day 14: value receipts at weighted average cost, true them up when the bills land."""
        self.wac_fn = fn("Wac", "wac", timeout_s=60, handler="handler.on_event", name="wac")
        self.wac_dlq = sqs.Queue(
            self, "WacDeadLetters", queue_name="truemargin-wac-dlq",
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            retention_period=Duration.days(14), removal_policy=RemovalPolicy.DESTROY)

        def target() -> event_targets.LambdaFunction:
            return event_targets.LambdaFunction(self.wac_fn, retry_attempts=2, max_event_age=Duration.hours(1),
                                                dead_letter_queue=self.wac_dlq)

        self.wac_receipt_rule = events.Rule(
            self, "WacReceiptRule", rule_name="truemargin-wac-receipt",
            description="A receipt was stored: value its accepted units at weighted average cost",
            event_pattern=events.EventPattern(source=[RECEIPT_SOURCE], detail_type=[RECEIPT_DETAIL_TYPE]),
            targets=[target()])
        self.wac_bill_rule = events.Rule(
            self, "WacBillRule", rule_name="truemargin-wac-true-up",
            description="A freight bill or entry summary posted: true up the shipment's cost layers",
            event_pattern=events.EventPattern(source=[LEDGER_SOURCE], detail_type=COST_BILLS),
            targets=[target()])
        self.wac_api = fn("WacApi", "wac", timeout_s=30, handler="handler.api", name="wac-api")
        api.add_routes(path="/inventory/{sku}/cost", methods=[apigw.HttpMethod.GET],
                       integration=integ.HttpLambdaIntegration("WacIntegration", self.wac_api))

    def _stock_recon(self, stack: Stack, fn: Callable[..., lambda_.Function], api: apigw.HttpApi) -> None:
        """Day 15: the nightly count against the book, and the inventory read routes."""
        import json
        self.recon_fn = fn("StockRecon", "stock_recon", timeout_s=300, handler="handler.nightly", name="stock-recon",
                           env={"CIN7_SECRET_ARN": self.secret.secret_arn,
                                "STOCK_LOCATIONS": json.dumps(STOCK_LOCATIONS)})
        self.secret.grant_read(self.recon_fn)
        self.recon_dlq = sqs.Queue(
            self, "StockReconDeadLetters", queue_name="truemargin-stock-recon-dlq",
            encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            retention_period=Duration.days(14), removal_policy=RemovalPolicy.DESTROY)
        self.recon_schedule_role = iam.Role(
            self, "StockReconScheduleRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com", conditions={"StringEquals": {
                "aws:SourceAccount": stack.account,
                "aws:SourceArn": f"arn:aws:scheduler:{stack.region}:{stack.account}:schedule/default/"
                                 f"{STOCK_RECON_SCHEDULE}"}}),
            description="EventBridge Scheduler: invoke the stock reconciliation Lambda and park failures, nothing else")
        self.recon_schedule = scheduler.Schedule(
            self, "StockReconSchedule", schedule_name=STOCK_RECON_SCHEDULE,
            description="Nightly: Cin7 stock on hand against TrueMargin's book",
            schedule=scheduler.ScheduleExpression.cron(**STOCK_RECON_AT, time_zone=TimeZone.AMERICA_NEW_YORK),
            target=targets.LambdaInvoke(self.recon_fn, role=self.recon_schedule_role, retry_attempts=2,
                                        max_event_age=Duration.hours(2), dead_letter_queue=self.recon_dlq,
                                        input=scheduler.ScheduleTargetInput.from_object({"source": "schedule"})))
        self.recon_api = fn("StockReconApi", "stock_recon", timeout_s=30, handler="handler.api",
                            name="stock-recon-api")
        recon_int = integ.HttpLambdaIntegration("StockReconIntegration", self.recon_api)
        api.add_routes(path="/inventory/reconciliation/{date}", methods=[apigw.HttpMethod.GET], integration=recon_int)
        api.add_routes(path="/inventory/{sku}/reorder", methods=[apigw.HttpMethod.GET], integration=recon_int)

    def _debit_notes(self, stack: Stack, fn: Callable[..., lambda_.Function], api: apigw.HttpApi) -> None:
        """Day 13: draft, wait for a person, settle."""
        machine_arn = stack.format_arn(service="states", resource="stateMachine", resource_name=DEBIT_NOTE_MACHINE,
                                       arn_format=ArnFormat.COLON_RESOURCE_NAME)
        bus_arn = f"arn:aws:events:{stack.region}:{stack.account}:event-bus/default"

        # The notes Oakline issues, by content hash. Private, encrypted, TLS only, versioned, kept.
        self.notes_bucket = s3.Bucket(
            self, "DebitNotes", block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True, versioned=True,
            removal_policy=RemovalPolicy.RETAIN)
        prefix = self.notes_bucket.arn_for_objects("debit-notes/*")

        # The system's steps. It may write PDFs and use the database; it may not resume its own wait.
        self.note_fn = fn("DebitNote", "debit_note", timeout_s=60, name="debit-note",
                          env={"NOTES_BUCKET": self.notes_bucket.bucket_name})
        self.note_fn.add_to_role_policy(iam.PolicyStatement(actions=["s3:PutObject"], resources=[prefix]))

        # The person's door: read a note, decide it. It may resume this workflow and read the PDFs.
        self.note_api = fn("DebitNoteApi", "debit_note_api", timeout_s=30, name="debit-note-api",
                           env={"NOTES_BUCKET": self.notes_bucket.bucket_name,
                                "SYSTEM_ROLES": self.note_fn.role.role_name})
        self.note_api.add_to_role_policy(iam.PolicyStatement(
            actions=["states:SendTaskSuccess", "states:SendTaskFailure"], resources=[machine_arn]))
        self.note_api.add_to_role_policy(iam.PolicyStatement(actions=["s3:GetObject"], resources=[prefix]))
        note_int = integ.HttpLambdaIntegration("DebitNoteIntegration", self.note_api)
        api.add_routes(path="/debit-notes/{noteNumber}", methods=[apigw.HttpMethod.GET], integration=note_int)
        api.add_routes(path="/debit-notes/{noteNumber}/decision", methods=[apigw.HttpMethod.POST],
                       integration=note_int)
        api.add_routes(path="/suppliers/{supplierCode}/credit", methods=[apigw.HttpMethod.GET], integration=note_int)

        # After a match: start a note per short, and put the shipment's Goods Received for the ledger.
        for f in (self.match_fn, self.match_api):
            f.add_environment("DEBIT_NOTE_MACHINE_ARN", machine_arn)
            f.add_environment("EVENT_BUS_NAME", "default")
            f.add_to_role_policy(iam.PolicyStatement(actions=["states:StartExecution"], resources=[machine_arn]))
            f.add_to_role_policy(iam.PolicyStatement(
                actions=["events:PutEvents"], resources=[bus_arn],
                conditions={"StringEquals": {"events:source": LEDGER_SOURCE}}))

        # ---- the workflow ---------------------------------------------------------------------
        def step(cid: str, payload: dict, result_path: str) -> tasks.LambdaInvoke:
            return tasks.LambdaInvoke(self, cid, lambda_function=self.note_fn, payload_response_only=True,
                                      payload=sfn.TaskInput.from_object(payload), result_path=result_path,
                                      retry_on_service_exceptions=True)

        note_no = sfn.JsonPath.string_at("$.draft.noteNumber")
        draft = step("Draft debit note", {"action": "draft", "varianceKey": sfn.JsonPath.string_at("$.varianceKey")},
                     "$.draft")
        wait = tasks.LambdaInvoke(
            self, "Wait for a person", lambda_function=self.note_fn,
            integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
            payload=sfn.TaskInput.from_object({"action": "await", "noteNumber": note_no,
                                               "token": sfn.JsonPath.task_token}),
            task_timeout=sfn.Timeout.duration(DECISION_WAIT), result_path="$.decision")
        escalate = step("Escalate to the controller", {"action": "escalate", "noteNumber": note_no}, "$.escalation")
        settle = step("Settle the credit", {"action": "settle", "noteNumber": note_no}, "$.settled")
        record_reject = step("Record the rejection", {"action": "rejected", "noteNumber": note_no}, "$.rejected")
        default_bus = events.EventBus.from_event_bus_name(self, "LedgerBus", "default")

        def announce(cid: str, at: str) -> tasks.EventBridgePutEvents:
            return tasks.EventBridgePutEvents(self, cid, entries=[tasks.EventBridgePutEventsEntry(
                event_bus=default_bus, source=LEDGER_SOURCE,
                detail_type=sfn.JsonPath.string_at(f"{at}.event.detailType"),
                detail=sfn.TaskInput.from_json_path_at(f"{at}.event.detail"))], result_path=sfn.JsonPath.DISCARD)

        nothing = sfn.Succeed(self, "Nothing to claim from the supplier")
        settled = sfn.Succeed(self, "Settled")
        dropped = sfn.Succeed(self, "Claim dropped")
        give_up = sfn.Fail(self, "No decision", error="NoDecision",
                           cause="Nobody decided the debit note after the controller was asked; the exception is open")

        wait.add_catch(escalate, errors=["States.Timeout"], result_path="$.timeout")
        wait.add_catch(record_reject, errors=[REJECTED_ERROR], result_path="$.rejection")
        again = sfn.Choice(self, "Asked the controller enough?")
        again.when(sfn.Condition.number_greater_than_equals("$.escalation.attempts", MAX_ESCALATIONS), give_up)
        again.otherwise(wait)
        escalate.next(again)
        wait.next(settle)
        tell = sfn.Choice(self, "Anything for the ledger?")
        tell.when(sfn.Condition.is_present("$.settled.event"), announce("Announce the settlement", "$.settled")
                  .next(settled))
        tell.otherwise(settled)
        settle.next(tell)
        record_reject.next(announce("Announce the rejection", "$.rejected")).next(dropped)

        route = sfn.Choice(self, "Whose loss, and is it decided?")
        route.when(sfn.Condition.or_(sfn.Condition.string_equals("$.draft.outcome", "not_supplier"),
                                     sfn.Condition.string_equals("$.draft.outcome", "within_tolerance")), nothing)
        route.when(sfn.Condition.string_equals("$.draft.status", "rejected"), dropped)
        route.when(sfn.Condition.or_(sfn.Condition.string_equals("$.draft.status", "approved"),
                                     sfn.Condition.string_equals("$.draft.status", "applied")), settle)
        route.otherwise(wait)
        draft.next(route)

        self.debit_note_machine = sfn.StateMachine(
            self, "DebitNoteFlow", state_machine_name=DEBIT_NOTE_MACHINE,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_chainable(draft),
            timeout=Duration.days(30), tracing_enabled=True,
            logs=sfn.LogOptions(destination=logs.LogGroup(self, "DebitNoteFlowLogs",
                                                          retention=logs.RetentionDays.ONE_WEEK,
                                                          removal_policy=RemovalPolicy.DESTROY),
                                level=sfn.LogLevel.ERROR))
