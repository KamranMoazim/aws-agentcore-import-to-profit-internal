"""Day 25: the supplier comms agent drafts letters; a person sends them. Inbound mail is screened
for bank-change requests by rules.

    person ──token──> comms API ──async──> worker ──token──> Runtime (checks the JWT)
                         │                                    │ same token
                         │ POST /letters/{id}/send            ▼
                         ▼                      Gateway (checks the JWT) ──IAM role──> comms-tools Lambda
                    SES SendEmail                                                   (read facts, store a draft)
           (one From address, recipient from the supplier master)

    mail/ object ──EventBridge──> mail-screen Lambda ──> vendor_bank_change exception (payee held from runs)

The agent's role can call the model and write its logs. It has no SES, database or payment rights,
and its Gateway has no tool that sends or names a recipient. ses:SendEmail exists once in this stack,
on the comms API, which only sends a letter a person approved, to the address the supplier master holds.
"""
from __future__ import annotations

from functools import partial
from typing import Callable

from aws_cdk import IgnoreMode, NestedStack, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from constructs import Construct

from truemargin.comms import tools
from truemargin_stack.delays import DEFAULT_MODEL, ROOT, model_arns
from truemargin_stack.triage import MCP_VERSION, _jwt, _schema

RUNTIME_NAME = "truemargin_supplier_comms"
GATEWAY_NAME = "truemargin-supplier-comms"
DEFAULT_FROM = "accounts@truemargin.example"
AGENT_IMAGE_FILES = ["*", "!agents/supplier_comms/**", "!truemargin/__init__.py", "!truemargin/money.py",
                     "!truemargin/triage/__init__.py", "!truemargin/triage/agent_contract.py",
                     "!truemargin/comms/__init__.py", "!truemargin/comms/agent_contract.py",
                     "!truemargin/comms/letters.py"]
RUNTIME_ACTIONS = ("bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
                   "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams",
                   "xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData",
                   "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage",
                   "ecr:GetAuthorizationToken")


def tool_definitions() -> list[agentcore.CfnGatewayTarget.ToolDefinitionProperty]:
    return [agentcore.CfnGatewayTarget.ToolDefinitionProperty(
                name=t["name"], description=t["description"], input_schema=_schema(t["inputSchema"]))
            for t in tools.gateway_tools()]


class SupplierComms(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 users: cognito.IUserPool, client: cognito.IUserPoolClient, inbox: s3.IBucket,
                 from_address: str | None = None, model_id: str | None = None) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        model_id = model_id or DEFAULT_MODEL
        self.from_address = from_address or DEFAULT_FROM
        from_domain = self.from_address.rsplit("@", 1)[-1]

        # ---- the agent's two tools, behind their own Gateway ------------------------------------
        self.tools_fn = fn("CommsTools", "comms_tools", timeout_s=30, name="comms-tools")
        gateway_role = iam.Role(self, "GatewayRole", assumed_by=iam.ServicePrincipal(
            "bedrock-agentcore.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": stack.account}}),
            description="The comms Gateway: invoke the comms tools Lambda, nothing else")
        gateway_role.add_to_policy(iam.PolicyStatement(actions=["lambda:InvokeFunction"],
                                                       resources=[self.tools_fn.function_arn]))
        self.gateway = agentcore.CfnGateway(
            self, "Gateway", name=GATEWAY_NAME, role_arn=gateway_role.role_arn, protocol_type="MCP",
            description="The comms agent's only door: read a letter's facts, store a draft. Nothing sends.",
            authorizer_type="CUSTOM_JWT",
            authorizer_configuration=agentcore.CfnGateway.AuthorizerConfigurationProperty(
                custom_jwt_authorizer=agentcore.CfnGateway.CustomJWTAuthorizerConfigurationProperty(
                    **_jwt(users, client, stack))),
            protocol_configuration=agentcore.CfnGateway.GatewayProtocolConfigurationProperty(
                mcp=agentcore.CfnGateway.MCPGatewayConfigurationProperty(
                    supported_versions=[MCP_VERSION],
                    instructions="Tools for drafting letters to suppliers. get_letter_facts returns what a letter "
                                 "may say; save_draft checks a draft and stores it for a person to send.")))
        self.gateway.node.add_dependency(gateway_role)
        self.target = agentcore.CfnGatewayTarget(
            self, "Target", name=tools.TARGET, gateway_identifier=self.gateway.attr_gateway_identifier,
            description="Lambda target for get_letter_facts and save_draft",
            credential_provider_configurations=[agentcore.CfnGatewayTarget.CredentialProviderConfigurationProperty(
                credential_provider_type="GATEWAY_IAM_ROLE")],
            target_configuration=agentcore.CfnGatewayTarget.TargetConfigurationProperty(
                mcp=agentcore.CfnGatewayTarget.McpTargetConfigurationProperty(
                    lambda_=agentcore.CfnGatewayTarget.McpLambdaTargetConfigurationProperty(
                        lambda_arn=self.tools_fn.function_arn,
                        tool_schema=agentcore.CfnGatewayTarget.ToolSchemaProperty(
                            inline_payload=tool_definitions())))))

        # ---- the agent: a model and its logs, nothing else -------------------------------------
        image = ecr_assets.DockerImageAsset(
            self, "AgentImage", directory=str(ROOT), file="agents/supplier_comms/Dockerfile",
            platform=ecr_assets.Platform.LINUX_ARM64, ignore_mode=IgnoreMode.DOCKER, exclude=AGENT_IMAGE_FILES)
        self.role = iam.Role(self, "AgentRole", assumed_by=iam.ServicePrincipal(
            "bedrock-agentcore.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": stack.account}}),
            description="The supplier comms agent: its image, its logs, one model. No email, data or payment rights.")
        image.repository.grant_pull(self.role)
        self.role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=model_arns(stack, model_id)))
        self.role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
            resources=[f"arn:aws:logs:{stack.region}:{stack.account}:log-group:/aws/bedrock-agentcore/runtimes/*"]))
        self.role.add_to_policy(iam.PolicyStatement(
            actions=["xray:PutTraceSegments", "xray:PutTelemetryRecords"], resources=["*"]))
        self.role.add_to_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}))
        jwt = _jwt(users, client, stack)
        self.runtime = agentcore.CfnRuntime(
            self, "Agent", agent_runtime_name=RUNTIME_NAME, role_arn=self.role.role_arn,
            description="Drafts debit notes, short-ship claims and delay inquiries for a person to send",
            agent_runtime_artifact=agentcore.CfnRuntime.AgentRuntimeArtifactProperty(
                container_configuration=agentcore.CfnRuntime.ContainerConfigurationProperty(
                    container_uri=image.image_uri)),
            network_configuration=agentcore.CfnRuntime.NetworkConfigurationProperty(network_mode="PUBLIC"),
            protocol_configuration="HTTP",
            authorizer_configuration=agentcore.CfnRuntime.AuthorizerConfigurationProperty(
                custom_jwt_authorizer=agentcore.CfnRuntime.CustomJWTAuthorizerConfigurationProperty(**jwt)),
            request_header_configuration=agentcore.CfnRuntime.RequestHeaderConfigurationProperty(
                request_header_allowlist=["Authorization"]),
            environment_variables={"MODEL_ID": model_id, "GATEWAY_URL": self.gateway.attr_gateway_url})
        self.runtime.node.add_dependency(self.role)

        # ---- the API people call; the only SES right in the stack ------------------------------
        self.worker_fn = fn("CommsWorker", "comms_api", timeout_s=180, name="comms-worker", handler="handler.worker",
                            env={"AGENT_RUNTIME_ARN": self.runtime.attr_agent_runtime_arn})
        self.api_fn = fn("CommsApi", "comms_api", timeout_s=30, name="comms-api",
                         env={"WORKER_FUNCTION": self.worker_fn.function_name, "FROM_ADDRESS": self.from_address})
        self.worker_fn.grant_invoke(self.api_fn)
        self.api_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ses:SendEmail"],
            resources=[stack.format_arn(service="ses", resource="identity", resource_name=from_domain),
                       stack.format_arn(service="ses", resource="identity", resource_name=self.from_address)],
            conditions={"StringEquals": {"ses:FromAddress": self.from_address}}))
        integration = integ.HttpLambdaIntegration("CommsIntegration", self.api_fn)
        api.add_routes(path="/exceptions/{id}/letters", methods=[apigw.HttpMethod.GET, apigw.HttpMethod.POST],
                       integration=integration)
        api.add_routes(path="/letters/{id}/send", methods=[apigw.HttpMethod.POST], integration=integration)
        api.add_routes(path="/letters/{id}/reject", methods=[apigw.HttpMethod.POST], integration=integration)

        # ---- inbound: every email screened for a request to pay somewhere new -------------------
        self.screen_fn = fn("MailScreen", "mail_screen", timeout_s=30, name="mail-screen")
        inbox.grant_read(self.screen_fn, "mail/*")
        self.screen_rule = events.Rule(
            self, "OnInboundMail",
            event_pattern=events.EventPattern(
                source=["aws.s3"], detail_type=["Object Created"],
                detail={"bucket": {"name": [inbox.bucket_name]}, "object": {"key": [{"prefix": "mail/"}]}}),
            targets=[targets.LambdaFunction(self.screen_fn, retry_attempts=2)])

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.tools_fn, self.worker_fn, self.api_fn, self.screen_fn]


class CommsStack(NestedStack):
    """Day 25 in its own nested stack, so the app stack stays under CloudFormation's 500 resources.
    The letter routes stay on the inbox API in the parent; everything else lives here."""

    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], **kwargs) -> None:
        super().__init__(scope, cid, description="TrueMargin day 25: supplier letters and the bank-change screen")
        self.comms = SupplierComms(self, "Comms", fn=partial(fn, scope=self), **kwargs)
