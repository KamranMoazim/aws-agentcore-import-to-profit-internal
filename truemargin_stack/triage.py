"""Day 22: the triage agent on AgentCore, behind a Gateway, with Memory and one identity.

    person ──Cognito token──> triage API ──async──> worker ──token──> Runtime (checks the JWT)
                                                                        │ same token
                                                                        ▼
                         Gateway (checks the JWT) ──IAM role──> triage-read Lambda   (five read tools)
                            │                                 ├> triage-propose Lambda (decision record)
                            │                                 └> triage-resolve Lambda (day 23: settle alone)
                            └─ Policy engine (day 23): one Cedar policy per decision right; default deny

The Runtime role can call the model, write its logs and use its own Memory. It has no database,
S3, Secrets Manager, email or payment rights, and none to invoke a Lambda: everything it learns
or changes goes through the Gateway, where day 23's Cedar policy will sit.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import IgnoreMode
from constructs import Construct

from truemargin.triage import cedar, memory_rules, tools
from truemargin_stack.delays import DEFAULT_MODEL, ROOT, model_arns

RUNTIME_NAME = "truemargin_triage"
GATEWAY_NAME = "truemargin-triage"
MEMORY_NAME = "truemargin_triage_memory"
MCP_VERSION = "2025-03-26"
POLICY_ENGINE_NAME = "truemargin_decision_rights"
POLICY_MODES = ("LOG_ONLY", "ENFORCE")
# The Gateway asks the policy engine about every tool call; without these it can't attach the engine.
POLICY_ACTIONS = ("bedrock-agentcore:GetPolicyEngine", "bedrock-agentcore:AuthorizeAction",
                  "bedrock-agentcore:PartiallyAuthorizeActions")
AGENT_IMAGE_FILES = ["*", "!agents/triage/**", "!truemargin/__init__.py", "!truemargin/triage/__init__.py",
                     "!truemargin/triage/agent_contract.py", "!truemargin/triage/memory_rules.py"]
# Everything the agent's role may do. tests/infra/test_triage.py checks the role against this list.
RUNTIME_ACTIONS = ("bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
                   "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams",
                   "xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData",
                   "bedrock-agentcore:CreateEvent", "bedrock-agentcore:ListEvents", "bedrock-agentcore:GetEvent",
                   "bedrock-agentcore:RetrieveMemoryRecords", "bedrock-agentcore:ListMemoryRecords",
                   "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage",
                   "ecr:GetAuthorizationToken")


def _schema(d: dict) -> agentcore.CfnGatewayTarget.SchemaDefinitionProperty:
    return agentcore.CfnGatewayTarget.SchemaDefinitionProperty(
        type=d["type"], description=d.get("description"), required=d.get("required"),
        items=_schema(d["items"]) if "items" in d else None,
        properties={k: _schema(v) for k, v in d["properties"].items()} if "properties" in d else None)


def tool_definitions(target: str) -> list[agentcore.CfnGatewayTarget.ToolDefinitionProperty]:
    return [agentcore.CfnGatewayTarget.ToolDefinitionProperty(
                name=t["name"], description=t["description"], input_schema=_schema(t["inputSchema"]))
            for t in tools.gateway_tools(target)]


def _jwt(pool: cognito.IUserPool, client: cognito.IUserPoolClient, stack: Stack) -> dict:
    return {"discovery_url": f"https://cognito-idp.{stack.region}.amazonaws.com/{pool.user_pool_id}"
                             "/.well-known/openid-configuration",
            "allowed_clients": [client.user_pool_client_id]}


class Triage(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 users: cognito.IUserPool, client: cognito.IUserPoolClient, model_id: str | None = None,
                 policy_mode: str = "LOG_ONLY") -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        model_id = model_id or DEFAULT_MODEL
        self.model_id = model_id
        if policy_mode not in POLICY_MODES:
            raise ValueError(f"policy_mode must be one of {', '.join(POLICY_MODES)}, not {policy_mode!r}")
        self.policy_mode = policy_mode

        # ---- the tools: one Lambda per Gateway target, so reading, proposing and settling stay apart
        self.read_fn = fn("TriageRead", "triage_read", timeout_s=30, name="triage-read")
        self.propose_fn = fn("TriagePropose", "triage_propose", timeout_s=30, name="triage-propose",
                             env={"MODEL_ID": model_id})
        self.resolve_fn = fn("TriageResolve", "triage_resolve", timeout_s=30, name="triage-resolve",
                             env={"MODEL_ID": model_id})

        # ---- day 23: decision rights, judged by Cedar on every tool call --------------------------
        self.policy_engine = agentcore.CfnPolicyEngine(
            self, "PolicyEngine", name=POLICY_ENGINE_NAME,
            description="What the triage agent may do through the Gateway: read, propose, and settle a "
                        "small variance inside PLAN.md's decision rights. Everything else is denied.")

        gateway_role = iam.Role(self, "GatewayRole", assumed_by=iam.ServicePrincipal(
            "bedrock-agentcore.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": stack.account}}),
            description="The triage Gateway: invoke its tool Lambdas and ask its policy engine, nothing else")
        gateway_role.add_to_policy(iam.PolicyStatement(
            actions=["lambda:InvokeFunction"],
            resources=[self.read_fn.function_arn, self.propose_fn.function_arn, self.resolve_fn.function_arn]))
        # The gateway's own ARN by pattern: naming self.gateway here would make the role wait on the gateway
        # that waits on the role.
        gateway_arns = stack.format_arn(service="bedrock-agentcore", resource="gateway",
                                        resource_name=f"{GATEWAY_NAME}-*")
        gateway_role.add_to_policy(iam.PolicyStatement(
            actions=list(POLICY_ACTIONS), resources=[self.policy_engine.attr_policy_engine_arn, gateway_arns]))

        self.gateway = agentcore.CfnGateway(
            self, "Gateway", name=GATEWAY_NAME, role_arn=gateway_role.role_arn, protocol_type="MCP",
            description="The triage agent's only door: five read tools, one proposal tool, one settle tool",
            authorizer_type="CUSTOM_JWT",
            authorizer_configuration=agentcore.CfnGateway.AuthorizerConfigurationProperty(
                custom_jwt_authorizer=agentcore.CfnGateway.CustomJWTAuthorizerConfigurationProperty(
                    **_jwt(users, client, stack))),
            protocol_configuration=agentcore.CfnGateway.GatewayProtocolConfigurationProperty(
                mcp=agentcore.CfnGateway.MCPGatewayConfigurationProperty(
                    supported_versions=[MCP_VERSION],
                    instructions="Tools for triaging TrueMargin exceptions. Read tools return records with refs; "
                                 "propose_resolution records a proposal for a person to decide; "
                                 "resolve_within_tolerance settles a small variance inside the decision rights.")),
            policy_engine_configuration=agentcore.CfnGateway.GatewayPolicyEngineConfigurationProperty(
                arn=self.policy_engine.attr_policy_engine_arn, mode=policy_mode))
        self.gateway.node.add_dependency(gateway_role)

        # One policy per statement in policies/decision_rights.cedar, each naming this gateway.
        self.policies = {}
        for pid, statement in cedar.statements():
            self.policies[pid] = agentcore.CfnPolicy(
                self, f"Policy{pid.title().replace('_', '')}", name=pid,
                policy_engine_id=self.policy_engine.attr_policy_engine_id,
                description=f"Decision rights: {pid.replace('_', ' ')}",
                definition=agentcore.CfnPolicy.PolicyDefinitionProperty(
                    cedar=agentcore.CfnPolicy.CedarPolicyProperty(
                        statement=cedar.render(statement, self.gateway.attr_gateway_arn))),
                validation_mode="FAIL_ON_ANY_FINDINGS")

        self.targets = {}
        for target, f in ((tools.READ_TARGET, self.read_fn), (tools.PROPOSE_TARGET, self.propose_fn),
                          (tools.RESOLVE_TARGET, self.resolve_fn)):
            t = agentcore.CfnGatewayTarget(
                self, f"Target{target.title().replace('-', '')}", name=target,
                gateway_identifier=self.gateway.attr_gateway_identifier,
                description=f"Lambda target for {', '.join(x['name'] for x in tools.gateway_tools(target))}",
                credential_provider_configurations=[
                    agentcore.CfnGatewayTarget.CredentialProviderConfigurationProperty(
                        credential_provider_type="GATEWAY_IAM_ROLE")],
                target_configuration=agentcore.CfnGatewayTarget.TargetConfigurationProperty(
                    mcp=agentcore.CfnGatewayTarget.McpTargetConfigurationProperty(
                        lambda_=agentcore.CfnGatewayTarget.McpLambdaTargetConfigurationProperty(
                            lambda_arn=f.function_arn,
                            tool_schema=agentcore.CfnGatewayTarget.ToolSchemaProperty(
                                inline_payload=tool_definitions(target))))))
            self.targets[target] = t

        # ---- memory: working context per supplier, with expiry ------------------------------------
        self.memory = agentcore.CfnMemory(
            self, "Memory", name=MEMORY_NAME, event_expiry_duration=memory_rules.EVENT_EXPIRY_DAYS,
            description="Working notes about suppliers for triage. Facts stay in the database.",
            memory_strategies=[agentcore.CfnMemory.MemoryStrategyProperty(
                semantic_memory_strategy=agentcore.CfnMemory.SemanticMemoryStrategyProperty(
                    name=memory_rules.STRATEGY_NAME, namespaces=[memory_rules.NAMESPACE_TEMPLATE],
                    record_expiry_duration_days=memory_rules.RECORD_EXPIRY_DAYS,
                    description="Short notes on how a supplier's paperwork and shipments usually go"))])

        # ---- the agent ----------------------------------------------------------------------------
        image = ecr_assets.DockerImageAsset(
            self, "AgentImage", directory=str(ROOT), file="agents/triage/Dockerfile",
            platform=ecr_assets.Platform.LINUX_ARM64, ignore_mode=IgnoreMode.DOCKER, exclude=AGENT_IMAGE_FILES)
        self.role = iam.Role(self, "AgentRole", assumed_by=iam.ServicePrincipal(
            "bedrock-agentcore.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": stack.account}}),
            description="The triage agent: its image, its logs, one model, its own Memory. No data rights.")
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
        self.role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock-agentcore:CreateEvent", "bedrock-agentcore:ListEvents", "bedrock-agentcore:GetEvent",
                     "bedrock-agentcore:RetrieveMemoryRecords", "bedrock-agentcore:ListMemoryRecords"],
            resources=[self.memory.attr_memory_arn]))

        jwt = _jwt(users, client, stack)
        self.runtime = agentcore.CfnRuntime(
            self, "Agent", agent_runtime_name=RUNTIME_NAME, role_arn=self.role.role_arn,
            description="Reads the evidence on an exception and proposes a resolution for a person to decide",
            agent_runtime_artifact=agentcore.CfnRuntime.AgentRuntimeArtifactProperty(
                container_configuration=agentcore.CfnRuntime.ContainerConfigurationProperty(
                    container_uri=image.image_uri)),
            network_configuration=agentcore.CfnRuntime.NetworkConfigurationProperty(network_mode="PUBLIC"),
            protocol_configuration="HTTP",
            authorizer_configuration=agentcore.CfnRuntime.AuthorizerConfigurationProperty(
                custom_jwt_authorizer=agentcore.CfnRuntime.CustomJWTAuthorizerConfigurationProperty(**jwt)),
            request_header_configuration=agentcore.CfnRuntime.RequestHeaderConfigurationProperty(
                request_header_allowlist=["Authorization"]),
            environment_variables={"MODEL_ID": model_id, "GATEWAY_URL": self.gateway.attr_gateway_url,
                                   "MEMORY_ID": self.memory.attr_memory_id})
        self.runtime.node.add_dependency(self.role)

        # ---- the API people call -------------------------------------------------------------------
        self.worker_fn = fn("TriageWorker", "triage_api", timeout_s=180, name="triage-worker",
                            handler="handler.worker",
                            env={"AGENT_RUNTIME_ARN": self.runtime.attr_agent_runtime_arn})
        self.api_fn = fn("TriageApi", "triage_api", timeout_s=30, name="triage-api",
                         env={"WORKER_FUNCTION": self.worker_fn.function_name})
        self.worker_fn.grant_invoke(self.api_fn)
        integration = integ.HttpLambdaIntegration("TriageIntegration", self.api_fn)
        api.add_routes(path="/exceptions/{id}/triage", methods=[apigw.HttpMethod.POST], integration=integration)
        api.add_routes(path="/exceptions/{id}/decisions", methods=[apigw.HttpMethod.GET], integration=integration)

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.read_fn, self.propose_fn, self.resolve_fn, self.worker_fn, self.api_fn]
