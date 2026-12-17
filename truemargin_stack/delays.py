"""Day 7: delay detection and who it hurts.

The rules run inside the tracking Lambdas (a delay is decided where the ETA arrives) and put a
"Shipment Delayed" event on the default bus. A rule sends it to the delay-impact Lambda, which
reads Shopify, does the order arithmetic and asks one agent, on AgentCore Runtime, to explain
it. The agent has no tools and no access to anything but the facts it is handed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from aws_cdk import RemovalPolicy, SecretValue, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import IgnoreMode
from constructs import Construct

from db.delay_service import DETAIL_TYPE, SOURCE

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_NAME = "truemargin_delay_impact"      # letters, digits and underscores only
DEFAULT_MODEL = "us.anthropic.claude-sonnet-5"   # PLAN.md pins it; check the ID before deploying
# The agent image needs its own folder and the one shared contract file, nothing else.
AGENT_IMAGE_FILES = ["*", "!agents/delay_impact/**", "!truemargin/__init__.py",
                     "!truemargin/logistics/__init__.py", "!truemargin/logistics/delay_draft.py"]


def model_arns(stack: Stack, model_id: str) -> list[str]:
    """A cross-region profile (us.…) needs the profile and the model in every region it routes to."""
    if "." in model_id.split("anthropic")[0]:
        base = model_id.split(".", 1)[1]
        return [f"arn:aws:bedrock:{stack.region}:{stack.account}:inference-profile/{model_id}",
                f"arn:aws:bedrock:*::foundation-model/{base}"]
    return [f"arn:aws:bedrock:{stack.region}::foundation-model/{model_id}"]


class Delays(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 tracking_functions: list[lambda_.Function], model_id: str | None = None) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        model_id = model_id or DEFAULT_MODEL

        # Placeholders: set the shop and an Admin API token (read_orders, read_products,
        # read_inventory) with put-secret-value. Empty means "Shopify not connected yet".
        self.secret = secretsmanager.Secret(
            self, "ShopifySecret", secret_name="truemargin/shopify",
            description="Shopify shop domain and Admin API access token (read-only scopes)",
            secret_object_value={"shop": SecretValue.unsafe_plain_text(""),
                                 "token": SecretValue.unsafe_plain_text("")},
            removal_policy=RemovalPolicy.DESTROY)

        # ---- the agent ------------------------------------------------------------------------
        image = ecr_assets.DockerImageAsset(
            self, "AgentImage", directory=str(ROOT), file="agents/delay_impact/Dockerfile",
            platform=ecr_assets.Platform.LINUX_ARM64, ignore_mode=IgnoreMode.DOCKER, exclude=AGENT_IMAGE_FILES)
        role = iam.Role(self, "AgentRole", assumed_by=iam.ServicePrincipal(
            "bedrock-agentcore.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": stack.account}}),
            description="The delay-impact agent: pull its image, write its logs, call one model")
        image.repository.grant_pull(role)
        role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=model_arns(stack, model_id)))
        role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
            resources=[f"arn:aws:logs:{stack.region}:{stack.account}:log-group:/aws/bedrock-agentcore/runtimes/*"]))
        role.add_to_policy(iam.PolicyStatement(
            actions=["xray:PutTraceSegments", "xray:PutTelemetryRecords"], resources=["*"]))
        role.add_to_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}))

        self.runtime = agentcore.CfnRuntime(
            self, "Agent", agent_runtime_name=RUNTIME_NAME, role_arn=role.role_arn,
            description="Explains a late shipment to the people who decide what to tell customers",
            agent_runtime_artifact=agentcore.CfnRuntime.AgentRuntimeArtifactProperty(
                container_configuration=agentcore.CfnRuntime.ContainerConfigurationProperty(
                    container_uri=image.image_uri)),
            network_configuration=agentcore.CfnRuntime.NetworkConfigurationProperty(network_mode="PUBLIC"),
            protocol_configuration="HTTP",
            environment_variables={"MODEL_ID": model_id})
        self.runtime.node.add_dependency(role)
        self.model_id = model_id

        # ---- the Lambdas ----------------------------------------------------------------------
        self.impact_fn = fn("DelayImpact", "delay_impact", timeout_s=120, name="delay-impact",
                            env={"SHOPIFY_SECRET_ARN": self.secret.secret_arn,
                                 "AGENT_RUNTIME_ARN": self.runtime.attr_agent_runtime_arn})
        self.secret.grant_read(self.impact_fn)
        self.impact_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock-agentcore:InvokeAgentRuntime"],
            resources=[self.runtime.attr_agent_runtime_arn, f"{self.runtime.attr_agent_runtime_arn}/*"]))
        self.api_fn = fn("DelayApi", "delay_api", timeout_s=30)

        # The tracking Lambdas decide and announce; only they put this event.
        for f in tracking_functions:
            f.add_to_role_policy(iam.PolicyStatement(
                actions=["events:PutEvents"],
                resources=[f"arn:aws:events:{stack.region}:{stack.account}:event-bus/default"],
                conditions={"StringEquals": {"events:source": SOURCE, "events:detail-type": DETAIL_TYPE}}))
        self.rule = events.Rule(
            self, "ShipmentDelayed", rule_name="truemargin-shipment-delayed",
            description="A shipment the rules found late: find who it hurts",
            event_pattern=events.EventPattern(source=[SOURCE], detail_type=[DETAIL_TYPE]),
            targets=[targets.LambdaFunction(self.impact_fn, retry_attempts=2)])

        delays = integ.HttpLambdaIntegration("DelayIntegration", self.api_fn)
        api.add_routes(path="/shipments/{shipmentRef}/delays", methods=[apigw.HttpMethod.GET], integration=delays)
        api.add_routes(path="/delay-impacts/{impactId}/review", methods=[apigw.HttpMethod.POST], integration=delays)

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.impact_fn, self.api_fn]
