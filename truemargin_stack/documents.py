"""Day 2: the document pipeline.

SES (optional, needs a verified domain) writes raw mail to ``mail/``; people can also drop a PDF
in ``uploads/``. S3 sends "Object Created" to EventBridge, which starts one Step Functions
execution per object. The workflow registers each PDF by hash, skips files already seen,
runs Bedrock Data Automation, polls until it finishes, and stores the fields with their page
and box, checked against the PO.

Day 4 adds MatchItems before CrossCheck: every stored invoice and packing list line is matched to
our SKUs (exact confirmed mapping, or ranked suggestions for a person), with Titan embeddings.

Day 5 adds RaiseFlags after CrossCheck: every failed check becomes an ops.exception row a named
role owns (truemargin/flags.py), and each new one goes on EventBridge as "Exception raised".

Day 3 adds the packing list blueprint to the same project (BDA picks the blueprint that
matches each document) and a last step, CrossCheck, that holds each invoice against its
packing list and every packing list of a shipment against the container booked.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_bedrock as bedrock
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_ses as ses
from aws_cdk import aws_ses_actions as ses_actions
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

from truemargin import bda
from truemargin_stack.items import grant_embeddings

BLUEPRINT_NAME = "truemargin-commercial-invoice"
BLUEPRINTS = {                       # CloudFormation id -> (blueprint name, file in truemargin/blueprints)
    "InvoiceBlueprint": (BLUEPRINT_NAME, "commercial_invoice"),
    "PackingListBlueprint": ("truemargin-packing-list", "packing_list"),
    "EntrySummaryBlueprint": ("truemargin-entry-summary", "entry_summary"),
    "ForwarderInvoiceBlueprint": ("truemargin-forwarder-invoice", "forwarder_invoice"),
}
PROJECT_NAME = "truemargin-documents"
POLL_SECONDS = 15
MAX_POLLS = 40          # 10 minutes; a two-page invoice usually takes well under one


class DocumentPipeline(Construct):
    def __init__(self, scope: Construct, cid: str, *, inbox: s3.Bucket,
                 fn: Callable[..., lambda_.Function], inbox_domain: str | None = None,
                 bda_profile: str = "us.data-automation-v1") -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)

        # ---- Bedrock Data Automation: one blueprint per document type, one project -----------
        self.blueprints = {
            cfn_id: bedrock.CfnBlueprint(self, cfn_id, blueprint_name=name, type="DOCUMENT",
                                         schema=bda.load_blueprint(file))
            for cfn_id, (name, file) in BLUEPRINTS.items()}
        self.blueprint = self.blueprints["InvoiceBlueprint"]
        self.project = bedrock.CfnDataAutomationProject(
            self, "Project", project_name=PROJECT_NAME,
            project_description="Supplier, forwarder and broker documents for TrueMargin",
            custom_output_configuration={"blueprints": [
                {"blueprintArn": bp.attr_blueprint_arn, "blueprintStage": "LIVE"}
                for bp in self.blueprints.values()]},
            standard_output_configuration={"document": {
                "extraction": {"granularity": {"types": ["PAGE", "ELEMENT"]}, "boundingBox": {"state": "ENABLED"}},
                "outputFormat": {"textFormat": {"types": ["MARKDOWN"]},
                                 "additionalFileFormat": {"state": "DISABLED"}}}},
        )
        profile_arn = f"arn:aws:bedrock:{stack.region}:{stack.account}:data-automation-profile/{bda_profile}"

        # ---- Lambdas -----------------------------------------------------------------------
        self.intake = fn("DocIntake", "doc_intake", timeout_s=60, memory=512)
        inbox.grant_read(self.intake, "mail/*")
        inbox.grant_read(self.intake, "uploads/*")
        inbox.grant_put(self.intake, "documents/*")

        extract_env = {"PROJECT_ARN": self.project.attr_project_arn, "PROFILE_ARN": profile_arn,
                       "OUTPUT_BUCKET": inbox.bucket_name}
        self.start = fn("DocExtractStart", "doc_extract", timeout_s=30, handler="handler.start",
                        name="doc-extract-start", env=extract_env)
        self.check = fn("DocExtractCheck", "doc_extract", timeout_s=15, handler="handler.check",
                        name="doc-extract-check", env=extract_env, needs_db=False)
        self.fail = fn("DocExtractFailed", "doc_extract", timeout_s=15, handler="handler.mark_failed",
                       name="doc-extract-failed", env=extract_env)
        self.normalize = fn("DocNormalize", "doc_normalize", timeout_s=60, memory=512)
        self.crosscheck = fn("DocCrossCheck", "doc_crosscheck", timeout_s=60, memory=256)
        self.match_items = fn("ItemMatch", "item_match", timeout_s=120, memory=256)
        self.flags = fn("DocFlags", "doc_flags", timeout_s=60, memory=256)
        # Only its own events, only on the default bus.
        self.flags.add_to_role_policy(iam.PolicyStatement(
            actions=["events:PutEvents"],
            resources=[f"arn:aws:events:{stack.region}:{stack.account}:event-bus/default"],
            conditions={"StringEquals": {"events:source": "truemargin.exceptions"}}))
        grant_embeddings(self.match_items)

        # BDA reads the input and writes the output with the caller's permissions.
        inbox.grant_read(self.start, "documents/*")
        inbox.grant_put(self.start, "bda-output/*")
        self.start.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeDataAutomationAsync"],
            resources=[self.project.attr_project_arn,
                       f"arn:aws:bedrock:*:{stack.account}:data-automation-profile/*"]))
        self.check.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:GetDataAutomationStatus"],
            resources=[f"arn:aws:bedrock:{stack.region}:{stack.account}:data-automation-invocation/*"]))
        inbox.grant_read(self.normalize, "bda-output/*")

        # ---- Workflow ----------------------------------------------------------------------
        def invoke(name: str, f: lambda_.Function, **kw) -> tasks.LambdaInvoke:
            return tasks.LambdaInvoke(self, name, lambda_function=f, payload_response_only=True,
                                      retry_on_service_exceptions=True, **kw)

        mark_failed = invoke("MarkFailed", self.fail)
        skip = sfn.Pass(self, "SkipDuplicate", parameters={
            "documentId.$": "$.documentId", "status": "duplicate", "checks": []})
        start = invoke("StartExtraction", self.start, result_path="$.job")
        wait = sfn.Wait(self, "WaitForBda", time=sfn.WaitTime.duration(Duration.seconds(POLL_SECONDS)))
        check = invoke("CheckExtraction", self.check, input_path="$.job", result_path="$.job")
        normalize = invoke("Normalize", self.normalize)
        for t in (start, check, normalize):
            t.add_catch(mark_failed, errors=["States.ALL"], result_path="$.caught")
        done = sfn.Choice(self, "ExtractionDone?")
        done.when(sfn.Condition.string_equals("$.job.status", "Success"), normalize)
        done.when(sfn.Condition.or_(sfn.Condition.string_equals("$.job.status", "ServiceError"),
                                    sfn.Condition.string_equals("$.job.status", "ClientError")), mark_failed)
        done.when(sfn.Condition.number_greater_than_equals("$.job.attempts", MAX_POLLS), mark_failed)
        done.otherwise(wait)

        seen = sfn.Choice(self, "AlreadySeen?")
        seen.when(sfn.Condition.boolean_equals("$.duplicate", True), skip)
        seen.otherwise(start.next(wait).next(check).next(done))

        each = sfn.Map(self, "EachDocument", items_path="$.documents", max_concurrency=4,
                       result_path="$.results")
        each.item_processor(seen)
        intake = invoke("Intake", self.intake)
        done_ok = sfn.Succeed(self, "Done")
        # Every document is already stored; a failed cross check is recorded, not fatal.
        cross = invoke("CrossCheck", self.crosscheck,
                       payload=sfn.TaskInput.from_object({"documents": sfn.JsonPath.object_at("$.results")}),
                       result_path="$.crossCheck")
        # Day 5: checks become exceptions with owners, and new ones go on EventBridge. Runs even when
        # the cross check failed: a bank change on one invoice must not wait for a packing list.
        raise_flags = invoke("RaiseFlags", self.flags,
                             payload=sfn.TaskInput.from_object({"documents": sfn.JsonPath.object_at("$.results")}),
                             result_path="$.flags")
        raise_flags.add_catch(sfn.Pass(self, "RaiseFlagsFailed").next(done_ok), errors=["States.ALL"],
                              result_path="$.flagsError")
        cross.add_catch(sfn.Pass(self, "CrossCheckFailed").next(raise_flags), errors=["States.ALL"],
                        result_path="$.crossCheckError")
        # Day 4: lines to SKUs. Suggestions wait for a person; a failure here loses nothing stored.
        match_items = invoke("MatchItems", self.match_items,
                             payload=sfn.TaskInput.from_object({"documents": sfn.JsonPath.object_at("$.results")}),
                             result_path="$.itemMatch")
        match_items.add_catch(sfn.Pass(self, "MatchItemsFailed").next(cross), errors=["States.ALL"],
                              result_path="$.itemMatchError")
        definition = intake.next(each).next(match_items).next(cross).next(raise_flags).next(done_ok)

        self.state_machine = sfn.StateMachine(
            self, "Workflow", state_machine_name="truemargin-documents",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            timeout=Duration.hours(1), tracing_enabled=True,
            logs=sfn.LogOptions(destination=logs.LogGroup(self, "WorkflowLogs",
                                                          retention=logs.RetentionDays.ONE_WEEK,
                                                          removal_policy=RemovalPolicy.DESTROY),
                                level=sfn.LogLevel.ERROR))

        self.rule = events.Rule(
            self, "OnInboxObject",
            event_pattern=events.EventPattern(
                source=["aws.s3"], detail_type=["Object Created"],
                detail={"bucket": {"name": [inbox.bucket_name]},
                        "object": {"key": [{"prefix": "mail/"}, {"prefix": "uploads/"}]}}),
            targets=[targets.SfnStateMachine(self.state_machine)])

        # ---- SES inbound (only with a domain whose MX points at SES) ------------------------
        self.rule_set = None
        if inbox_domain:
            self.rule_set = ses.ReceiptRuleSet(self, "InboundMail", receipt_rule_set_name="truemargin-inbound")
            self.rule_set.add_rule("Invoices", recipients=[f"invoices@{inbox_domain}"],
                                   scan_enabled=True, tls_policy=ses.TlsPolicy.REQUIRE,
                                   actions=[ses_actions.S3(bucket=inbox, object_key_prefix="mail/")])
