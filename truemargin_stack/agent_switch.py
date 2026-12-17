"""Day 29: one switch that stops every agent, and a drain that hands their work to people.

    stop    a Cedar forbid per agent Gateway (policies/stop.cedar), added to the policy engine while the
            stop is on. Pulled at 3 a.m. by the game-day script's CreatePolicy, or at deploy with
            -c agent_stop=on. It bites only where the engine is in ENFORCE.
    drain   one AppConfig feature flag, drain_agents. The three Lambdas that start agents read it
            before they ask; while it is on they don't, and a workflow hands everything an agent was
            holding to its owner with its evidence.

                  person on the inbox ── stop policy ──> CreatePolicy(stop_<gateway>) ──> Gateways deny
                          │                                     ▲
                          └─ StartDeployment(drain on) ─> AppConfig ─> triage / comms / delay Lambdas skip the agent
                                                            │
                          EventBridge every 15 min ─> truemargin-agent-drain
                                                      read switch -> find held -> Map: hand to owner -> verify

The drain half is a nested stack: the app stack is close to CloudFormation's 500-resource limit.
The stop half is a few policies on day 23's engine, so it lives with that engine in the app stack.
By default only triage has the engine; -c agent_switch_gateways=all attaches it to the comms and
reviewer Gateways too, in ENFORCE with permits for exactly the tools they already expose.
"""
from __future__ import annotations

import json
from typing import Callable

from aws_cdk import Duration, NestedStack, RemovalPolicy, Stack
from aws_cdk import aws_appconfig as appconfig
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

from truemargin.agent_switch import fleet, switch
from truemargin.triage import cedar

APP_NAME = "truemargin-agents"
ENV_NAME = "live"
PROFILE_NAME = "agent-switch"
STRATEGY_NAME = "truemargin-agent-switch-now"
STATE_MACHINE_NAME = "truemargin-agent-drain"
STOP_POLICY_NAME = "truemargin-agent-stop"
RESTART_POLICY_NAME = "truemargin-agent-restart"
SWEEP = Duration.minutes(15)
READ_ACTIONS = ("appconfig:StartConfigurationSession", "appconfig:GetLatestConfiguration")
SWITCH_MODES = ("triage", "all")
POLICY_ACTIONS = ("bedrock-agentcore:GetPolicyEngine", "bedrock-agentcore:AuthorizeAction",
                  "bedrock-agentcore:PartiallyAuthorizeActions")


class AgentSwitchStack(NestedStack):
    """AppConfig's flag, the drain workflow, and the two IAM policies people are given to use them."""

    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function],
                 policy_engine_arn: str, drain: bool = False) -> None:
        super().__init__(scope, cid, description="TrueMargin day 29: the agent switch and the drain")
        stack = Stack.of(self)

        # ---- the flag ---------------------------------------------------------------------------------
        self.app_resource = appconfig.CfnApplication(
            self, "App", name=APP_NAME, description="Switches that decide whether TrueMargin's agents run")
        self.env_resource = appconfig.CfnEnvironment(
            self, "Env", application_id=self.app_resource.ref, name=ENV_NAME,
            description="The one environment the Lambdas read")
        self.profile = appconfig.CfnConfigurationProfile(
            self, "Profile", application_id=self.app_resource.ref, name=PROFILE_NAME, location_uri="hosted",
            type="AWS.AppConfig.FeatureFlags", description=switch.FLAG_DESCRIPTION)
        # The deployed value only changes when this content changes, so redeploying the app during a
        # stop does not undo it. Deploying with -c agent_drain=on writes "on" here as well.
        self.version = appconfig.CfnHostedConfigurationVersion(
            self, "Version", application_id=self.app_resource.ref,
            configuration_profile_id=self.profile.ref, content_type="application/json",
            content=json.dumps(switch.hosted_content(drain, "deployed with -c agent_drain=on" if drain else "")))
        self.strategy = appconfig.CfnDeploymentStrategy(
            self, "Now", name=STRATEGY_NAME, deployment_duration_in_minutes=0, growth_factor=100,
            final_bake_time_in_minutes=0, replicate_to="NONE",
            description="A stop can't wait for a gradual rollout or a bake")
        appconfig.CfnDeployment(
            self, "Deployment", application_id=self.app_resource.ref, environment_id=self.env_resource.ref,
            configuration_profile_id=self.profile.ref, configuration_version=self.version.ref,
            deployment_strategy_id=self.strategy.ref)
        self.profile_arn = stack.format_arn(
            service="appconfig", resource="application",
            resource_name=f"{self.app_resource.ref}/environment/{self.env_resource.ref}"
                          f"/configuration/{self.profile.ref}")

        # ---- the drain workflow -----------------------------------------------------------------------
        self.drain_fn = fn("AgentDrain", "agent_switch", timeout_s=60, name="agent-drain", scope=self)
        self.grant_read(self.drain_fn)

        def step(name: str, payload: dict, result_path: str) -> tasks.LambdaInvoke:
            return tasks.LambdaInvoke(self, name, lambda_function=self.drain_fn, payload_response_only=True,
                                      payload=sfn.TaskInput.from_object(payload), result_path=result_path,
                                      task_timeout=sfn.Timeout.duration(Duration.seconds(90)))

        read = step("Read the switch", {"action": "switch"}, "$.switch")
        find = step("Find what agents hold", {"action": "find", "reason": sfn.JsonPath.string_at("$.switch.reason")},
                    "$.held")
        hand = tasks.LambdaInvoke(
            self, "Hand it to its owner", lambda_function=self.drain_fn, payload_response_only=True,
            payload=sfn.TaskInput.from_object({"action": "handoff",
                                               "exceptionId": sfn.JsonPath.number_at("$.exceptionId"),
                                               "reason": sfn.JsonPath.string_at("$.reason")}),
            task_timeout=sfn.Timeout.duration(Duration.seconds(90)))
        each = sfn.Map(self, "Each held exception", items_path="$.held.items", max_concurrency=5,
                       result_path="$.handed").item_processor(hand)
        verify = step("Check every one has an owner",
                      {"action": "verify", "held": sfn.JsonPath.list_at("$.held.items")}, "$.check")
        done = sfn.Succeed(self, "All with people")
        lost = sfn.Fail(self, "One is still with an agent", error="Unowned",
                        cause="an exception is still with an agent or has no owner; see the execution's input")
        running = sfn.Succeed(self, "Agents are running")
        start = read.next(sfn.Choice(self, "Drained?")
                          .when(sfn.Condition.boolean_equals("$.switch.drained", True),
                                find.next(each).next(verify).next(
                                    sfn.Choice(self, "Anyone left?")
                                    .when(sfn.Condition.boolean_equals("$.check.allOwned", True), done)
                                    .otherwise(lost)))
                          .otherwise(running))
        self.state_machine = sfn.StateMachine(
            self, "Drain", state_machine_name=STATE_MACHINE_NAME,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_chainable(start),
            timeout=Duration.minutes(30), tracing_enabled=True,
            logs=sfn.LogOptions(destination=logs.LogGroup(self, "DrainLogs", retention=logs.RetentionDays.ONE_WEEK,
                                                          removal_policy=RemovalPolicy.DESTROY),
                                level=sfn.LogLevel.ERROR))
        # A sweep every 15 minutes: with drain off it is one Lambda call that reads a flag.
        events.Rule(self, "Sweep", schedule=events.Schedule.rate(SWEEP),
                    description="Hand anything an agent holds to a person while drain is on",
                    targets=[targets.SfnStateMachine(self.state_machine)])

        # ---- who may pull it, who may put it back -----------------------------------------------------
        engine_policies = f"{policy_engine_arn}/policy/*"
        self.stop_policy = iam.ManagedPolicy(
            self, "StopPolicy", managed_policy_name=STOP_POLICY_NAME,
            description="Attach to every inbox role: stop the agents (add the stop policies, turn drain on) "
                        "and start the drain. Nothing here starts an agent again.",
            statements=[
                iam.PolicyStatement(sid="AddStop", actions=["bedrock-agentcore:CreatePolicy"],
                                    resources=[policy_engine_arn, engine_policies]),
                iam.PolicyStatement(sid="TurnDrainOn", actions=["appconfig:CreateHostedConfigurationVersion",
                                                                "appconfig:StartDeployment"],
                                    resources=[self._profile_resource(stack), self._env_resource(stack),
                                               self._strategy_resource(stack)]),
                iam.PolicyStatement(sid="Sweep", actions=["states:StartExecution"],
                                    resources=[self.state_machine.state_machine_arn]),
                iam.PolicyStatement(sid="Look", actions=["bedrock-agentcore:ListPolicies",
                                                         "bedrock-agentcore:GetPolicy",
                                                         "bedrock-agentcore:GetGateway"],
                                    resources=["*"]),
            ])
        self.restart_policy = iam.ManagedPolicy(
            self, "RestartPolicy", managed_policy_name=RESTART_POLICY_NAME,
            description="Attach to the controller only: take the stop policies off and turn drain off. "
                        "The game-day script also needs a second person's name; IAM can't count people.",
            statements=[
                iam.PolicyStatement(sid="RemoveStop", actions=["bedrock-agentcore:DeletePolicy"],
                                    resources=[engine_policies],
                                    conditions={"Bool": {"aws:MultiFactorAuthPresent": "true"}}),
                iam.PolicyStatement(sid="TurnDrainOff", actions=["appconfig:CreateHostedConfigurationVersion",
                                                                 "appconfig:StartDeployment"],
                                    resources=[self._profile_resource(stack), self._env_resource(stack),
                                               self._strategy_resource(stack)],
                                    conditions={"Bool": {"aws:MultiFactorAuthPresent": "true"}}),
            ])

    def _profile_resource(self, stack: Stack) -> str:
        return stack.format_arn(service="appconfig", resource="application",
                                resource_name=f"{self.app_resource.ref}/configurationprofile/{self.profile.ref}")

    def _env_resource(self, stack: Stack) -> str:
        return stack.format_arn(service="appconfig", resource="application",
                                resource_name=f"{self.app_resource.ref}/environment/{self.env_resource.ref}")

    def _strategy_resource(self, stack: Stack) -> str:
        return stack.format_arn(service="appconfig", resource="deploymentstrategy", resource_name=self.strategy.ref)

    def grant_read(self, f: lambda_.Function) -> None:
        """Wire one Lambda to the switch: where to read it, and the right to read only that."""
        f.add_environment("AGENT_SWITCH_APP", self.app_resource.ref)
        f.add_environment("AGENT_SWITCH_ENV", self.env_resource.ref)
        f.add_environment("AGENT_SWITCH_PROFILE", self.profile.ref)
        f.add_to_role_policy(iam.PolicyStatement(actions=list(READ_ACTIONS), resources=[self.profile_arn]))


class AgentStop(Construct):
    """The Cedar half, on day 23's policy engine: base permits for the Gateways it is attached to, and
    the stop policies while the stop is on."""

    def __init__(self, scope: Construct, cid: str, *, engine: agentcore.CfnPolicyEngine,
                 gateways: dict[str, tuple[str, iam.IRole | None, agentcore.CfnGateway]],
                 mode: str = "triage", stop: bool = False) -> None:
        """`gateways`: agent key -> (its ARN, its role, its CfnGateway). Triage is attached by day 23."""
        super().__init__(scope, cid)
        if mode not in SWITCH_MODES:
            raise ValueError(f"agent_switch_gateways must be one of {', '.join(SWITCH_MODES)}, not {mode!r}")
        stack = Stack.of(self)
        self.policies: dict[str, agentcore.CfnPolicy] = {}
        attached = ["triage"] + ([k for k in gateways if k != "triage"] if mode == "all" else [])
        for key in attached:
            arn, role, gw = gateways[key]
            if key != "triage":
                # Same engine, ENFORCE from the start: its permits allow exactly what the Gateway exposes.
                gw.add_property_override("PolicyEngineConfiguration",
                                         {"Arn": engine.attr_policy_engine_arn, "Mode": "ENFORCE"})
                role.add_to_principal_policy(iam.PolicyStatement(
                    actions=list(POLICY_ACTIONS),
                    resources=[engine.attr_policy_engine_arn,
                               stack.format_arn(service="bedrock-agentcore", resource="gateway",
                                                resource_name=f"{fleet.GATEWAYS[key].name}-*")]))
                for pid, body in fleet.base_statements(key):
                    self.policies[pid] = self._policy(pid, body, arn, engine)
            if stop:
                name = fleet.stop_policy_name(key)
                self.policies[name] = self._policy(name, fleet.stop_statement(), arn, engine)
        if stop:
            # A stop in LOG_ONLY only writes logs. Deploying the stop puts triage in ENFORCE as well.
            gateways["triage"][2].add_property_override("PolicyEngineConfiguration.Mode", "ENFORCE")
        self.attached = attached

    def _policy(self, name: str, body: str, arn: str, engine: agentcore.CfnPolicyEngine) -> agentcore.CfnPolicy:
        return agentcore.CfnPolicy(
            self, f"Policy{name.title().replace('_', '')}", name=name,
            policy_engine_id=engine.attr_policy_engine_id, validation_mode="FAIL_ON_ANY_FINDINGS",
            description=f"Day 29: {name}",
            definition=agentcore.CfnPolicy.PolicyDefinitionProperty(
                cedar=agentcore.CfnPolicy.CedarPolicyProperty(statement=cedar.render(body, arn))))
