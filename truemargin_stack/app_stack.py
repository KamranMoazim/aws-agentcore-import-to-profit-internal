"""App stack: document inbox, schema migrations, the PO API (day 1), the document pipeline (day 2),
the shipment API with packing list checks (day 3), the item API for SKU mapping (day 4), the
document reviewer agent on AgentCore with read-only tools (day 5), container tracking (day 6),
the exception inbox (day 21), the triage agent (day 22), approvals (day 24) and supplier letters
with the bank-change screen (day 25)."""
from __future__ import annotations

from aws_cdk import CustomResource, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authz
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import custom_resources as cr
from constructs import Construct

from db import migrate
from truemargin_stack.bundle import lambda_code
from truemargin_stack.data_stack import DB_NAME, DataStack
from truemargin_stack.delays import Delays
from truemargin_stack.agent_switch import AgentStop, AgentSwitchStack
from truemargin_stack.approvals import Approvals
from truemargin_stack.comms import CommsStack
from truemargin_stack.documents import DocumentPipeline
from truemargin_stack.duty import Duty
from truemargin_stack.freight import Freight
from truemargin_stack.items import grant_embeddings
from truemargin_stack.landed_cost import LandedCost
from truemargin_stack.ledger import Books
from truemargin_stack.receiving import Receiving
from truemargin_stack.reviewer import DocumentReviewer
from truemargin_stack.tracking import Tracking
from truemargin_stack.exceptions import ExceptionInbox
from truemargin_stack.ops_dashboard import OpsDashboard
from truemargin_stack.triage import Triage


class AppStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, data: DataStack, **kwargs) -> None:
        super().__init__(scope, cid, **kwargs)
        cluster, secret = data.cluster, data.secret

        # Supplier, forwarder and broker documents land here (SES inbound on day 2).
        self.inbox = s3.Bucket(
            self, "Inbox",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
            event_bridge_enabled=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[s3.LifecycleRule(noncurrent_version_expiration=Duration.days(90))],
        )

        db_env = {"CLUSTER_ARN": cluster.cluster_arn, "SECRET_ARN": secret.secret_arn, "DB_NAME": DB_NAME}

        code_cache: dict[tuple[str, str], lambda_.Code] = {}

        def fn(cid: str, handler_dir: str, timeout_s: int, memory: int = 256, *, handler: str = "handler.handler",
               name: str | None = None, env: dict | None = None, needs_db: bool = True,
               scope: Construct | None = None) -> lambda_.Function:
            owner = scope or self   # day 25: a nested stack passes itself; an asset belongs to one stack
            key = (owner.node.path, handler_dir)
            if key not in code_cache:
                code_cache[key] = lambda_code(handler_dir)
            name = name or handler_dir.replace("_", "-")
            f = lambda_.Function(
                owner, cid,
                function_name=f"truemargin-{name}",
                runtime=lambda_.Runtime.PYTHON_3_13,
                architecture=lambda_.Architecture.ARM_64,
                handler=handler,
                code=code_cache[key],
                timeout=Duration.seconds(timeout_s),
                memory_size=memory,
                environment={**(db_env if needs_db else {}), **(env or {})},
                log_group=logs.LogGroup(owner, f"{cid}Logs", retention=logs.RetentionDays.ONE_WEEK,
                                        removal_policy=RemovalPolicy.DESTROY),
            )
            if needs_db:
                grant_data_api(f, data)
            return f

        # Schema migrations, applied at deploy through the Data API.
        migrator = fn("Migrator", "migrate", timeout_s=600, env={"READER_SECRET_ARN": data.reader_secret.secret_arn})
        # Day 5: the migrator gives truemargin_reader (SELECT only) its password from its own secret.
        migrator.add_to_role_policy(iam.PolicyStatement(
            actions=["secretsmanager:GetSecretValue"], resources=[data.reader_secret.secret_arn]))
        provider = cr.Provider(self, "MigrationProvider", on_event_handler=migrator,
                               log_group=logs.LogGroup(self, "MigrationProviderLogs",
                                                       retention=logs.RetentionDays.ONE_WEEK,
                                                       removal_policy=RemovalPolicy.DESTROY))
        self.schema = CustomResource(self, "Schema", service_token=provider.service_token,
                                     properties={"Checksum": migrate.checksum_all()})

        # PO API: IAM-signed requests only (the back-office UI with Cognito comes on day 24).
        po_fn = fn("PoApi", "po_api", timeout_s=30)
        po_fn.node.add_dependency(self.schema)
        self.api = apigw.HttpApi(self, "Api", api_name="truemargin-api",
                                 default_authorizer=authz.HttpIamAuthorizer())
        po_int = integ.HttpLambdaIntegration("PoIntegration", po_fn)
        self.api.add_routes(path="/purchase-orders", methods=[apigw.HttpMethod.POST], integration=po_int)
        self.api.add_routes(path="/purchase-orders/{poNumber}", methods=[apigw.HttpMethod.GET], integration=po_int)

        # Day 2: documents in, read by Bedrock Data Automation, checked against the PO.
        self.documents = DocumentPipeline(
            self, "Documents", inbox=self.inbox, fn=fn,
            inbox_domain=self.node.try_get_context("inbox_domain"),
            bda_profile=self.node.try_get_context("bda_profile") or "us.data-automation-v1")
        for f in (self.documents.intake, self.documents.start, self.documents.fail, self.documents.normalize,
                  self.documents.crosscheck, self.documents.match_items, self.documents.flags):
            f.node.add_dependency(self.schema)

        # Day 3: the forwarder's booking, and the load check of every packing list against it.
        ship_fn = fn("ShipmentApi", "shipment_api", timeout_s=30)
        ship_fn.node.add_dependency(self.schema)
        ship_int = integ.HttpLambdaIntegration("ShipmentIntegration", ship_fn)
        self.api.add_routes(path="/shipments", methods=[apigw.HttpMethod.POST], integration=ship_int)
        self.api.add_routes(path="/shipments/{shipmentRef}", methods=[apigw.HttpMethod.GET], integration=ship_int)

        # Day 4: supplier codes to SKUs. Suggestions come from pgvector; only a signed-in person confirms.
        item_fn = fn("ItemApi", "item_api", timeout_s=60)
        item_fn.node.add_dependency(self.schema)
        grant_embeddings(item_fn)
        item_int = integ.HttpLambdaIntegration("ItemIntegration", item_fn)
        self.api.add_routes(path="/item-matches", methods=[apigw.HttpMethod.GET, apigw.HttpMethod.POST],
                            integration=item_int)
        for path in ("/sku-mappings", "/sku-mappings/rejections", "/sku-mappings/retire"):
            self.api.add_routes(path=path, methods=[apigw.HttpMethod.POST], integration=item_int)
        # Day 5: the first agent. It explains flagged documents and has no way to change anything.
        self.reviewer = DocumentReviewer(self, "Reviewer", data=data, fn=fn)
        self.reviewer.tools.node.add_dependency(self.schema)
        # Module 4 (days 16-20): the ledger, posting rules, FX, order margin, QuickBooks sync.
        self.books = Books(self, "Books", fn=fn, api=self.api, schema=self.schema)
        # Days 11-12: receipts from the 3PL's Cin7 Core, checked against the packing lists, then the three-way match.
        self.receiving = Receiving(self, "Receiving", fn=fn, api=self.api, depends_on=self.schema)
        # Day 21: the exception inbox people work from, with its own Cognito-authorized API.
        self.exceptions = ExceptionInbox(self, "Exceptions", fn=fn,
                                         alarm_email=self.node.try_get_context("alarm_email"))
        for f in (self.exceptions.api_fn, self.exceptions.aging_fn):
            f.node.add_dependency(self.schema)

        # Day 6: containers, bills of lading and milestones, one workflow per container.
        self.tracking = Tracking(self, "Tracking", fn=fn, api=self.api)
        for f in self.tracking.functions:
            f.node.add_dependency(self.schema)
        # Day 7: the rules decide a shipment is late; one agent explains whose orders it hurts.
        self.delays = Delays(self, "Delays", fn=fn, api=self.api,
                             tracking_functions=[self.tracking.webhook, self.tracking.poll],
                             model_id=self.node.try_get_context("agent_model_id"))
        for f in self.delays.functions:
            f.node.add_dependency(self.schema)
        # Day 22: the triage agent reads the evidence through a Gateway and proposes; a person decides.
        self.triage = Triage(self, "Triage", fn=fn, api=self.exceptions.api, users=self.exceptions.users,
                             client=self.exceptions.client, model_id=self.node.try_get_context("agent_model_id"),
                             # Day 23: the decision rights start in LOG_ONLY; -c policy_mode=ENFORCE turns them on
                             policy_mode=self.node.try_get_context("policy_mode") or "LOG_ONLY")
        for f in self.triage.functions:
            f.node.add_dependency(self.schema)
        # Day 8: duty estimated at departure, rates from the USITC, the broker's 7501 checked against it.
        self.duty = Duty(self, "Duty", fn=fn, api=self.api, normalize=self.documents.normalize)
        for f in self.duty.functions:
            f.node.add_dependency(self.schema)
        # Day 9: freight accrued at the quote when loaded, checked against the forwarder's bill.
        self.freight = Freight(self, "Freight", fn=fn, api=self.api, normalize=self.documents.normalize)
        for f in self.freight.functions:
            f.node.add_dependency(self.schema)
        # Day 10: landed cost, every cost spread over the lines by its own rule, versioned.
        self.landed_cost = LandedCost(self, "Costing", fn=fn, api=self.api)
        for f in self.landed_cost.functions:
            f.node.add_dependency(self.schema)
        # Day 28: the KPIs and the cost of a shipment, on one dashboard with alarms.
        self.ops = OpsDashboard(self, "Ops", fn=fn, runtime_names=[self.triage.runtime.agent_runtime_name,
                                                                    self.delays.runtime.agent_runtime_name],
                                alarm_email=self.node.try_get_context("alarm_email"),
                                transaction_search=self.node.try_get_context("transaction_search") == "on",
                                usage_log_group=self.node.try_get_context("agentcore_usage_log_group"))
        self.ops.kpi_fn.node.add_dependency(self.schema)

        # Day 24: a proposal waits for a person, who sees the evidence and decides; the workflow resumes.
        self.approvals = Approvals(self, "Approvals", fn=fn, api=self.exceptions.api, documents=self.inbox,
                                   proposer=self.triage.propose_fn)
        for f in self.approvals.functions:
            f.node.add_dependency(self.schema)
        # Day 25: the comms agent drafts letters, a person sends them; inbound mail is screened for bank changes.
        inbox_domain = self.node.try_get_context("inbox_domain")
        # It is a nested stack: this stack would pass CloudFormation's 500-resource limit with it.
        self.comms_stack = CommsStack(self, "Comms", fn=fn, api=self.exceptions.api, users=self.exceptions.users,
                                      client=self.exceptions.client, inbox=self.inbox,
                                      from_address=self.node.try_get_context("letters_from")
                                      or (f"accounts@{inbox_domain}" if inbox_domain else None),
                                      model_id=self.node.try_get_context("agent_model_id"))
        self.comms = self.comms_stack.comms
        self.comms_stack.node.add_dependency(self.schema)

        # Day 29: one switch for every agent. Drain is an AppConfig flag the three agent-starting Lambdas
        # read (nested stack); the stop is a Cedar forbid on day 23's policy engine.
        self.agent_switch = AgentSwitchStack(self, "AgentSwitch", fn=fn,
                                             policy_engine_arn=self.triage.policy_engine.attr_policy_engine_arn,
                                             drain=self.node.try_get_context("agent_drain") == "on")
        self.agent_switch.node.add_dependency(self.schema)
        for f in (self.triage.api_fn, self.triage.worker_fn, self.comms.api_fn, self.comms.worker_fn,
                  self.delays.impact_fn):
            self.agent_switch.grant_read(f)
        self.agent_stop = AgentStop(
            self, "AgentStop", engine=self.triage.policy_engine,
            gateways={"triage": (self.triage.gateway.attr_gateway_arn, None, self.triage.gateway),
                      "supplier_comms": (self.comms.gateway.attr_gateway_arn, self.comms.node.find_child("GatewayRole"),
                                         self.comms.gateway),
                      "document_reviewer": (self.reviewer.gateway.gateway_arn, self.reviewer.gateway.role,
                                            self.reviewer.gateway.node.default_child)},
            mode=self.node.try_get_context("agent_switch_gateways") or "triage",
            stop=self.node.try_get_context("agent_stop") == "on")


def grant_data_api(fn: lambda_.Function, data: DataStack) -> None:
    """Data API access written as identity policies in this stack.

    cluster.grant_data_api_access() would also edit the KMS key policy in the data stack to
    name this role, which makes the two stacks depend on each other. The key policy already
    lets account IAM policies grant use of the key, so the grant lives here instead, scoped
    to Secrets Manager calls.
    """
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement",
                 "rds-data:BeginTransaction", "rds-data:CommitTransaction",
                 "rds-data:RollbackTransaction"],
        resources=[data.cluster.cluster_arn]))
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
        resources=[data.secret.secret_arn]))
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["kms:Decrypt"], resources=[data.key.key_arn],
        conditions={"StringEquals": {"kms:ViaService": f"secretsmanager.{Stack.of(fn).region}.amazonaws.com"}}))
