"""Day 29 infrastructure: the drain flag in AppConfig, the drain workflow walked with tests/support/asl.py,
who may read and change the switch, and the stop policies on day 23's engine.

The drain half is a nested stack of the app stack; the stop half sits in the app stack with the
engine. Three contexts change it: agent_switch_gateways=all, agent_stop=on and agent_drain=on."""
import json
from fnmatch import fnmatchcase
from functools import lru_cache

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from tests.infra.test_documents import app_stack
from tests.support import asl
from truemargin.agent_switch import fleet, handoff, switch
from truemargin.exceptions import lifecycle, taxonomy
from truemargin_stack import agent_switch as sw
from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack

AGENT_STARTERS = ("truemargin-triage-api", "truemargin-triage-worker", "truemargin-comms-api",
                  "truemargin-comms-worker", "truemargin-delay-impact")


@lru_cache(maxsize=4)
def stack_with(**ctx) -> AppStack:
    if not ctx:
        return app_stack()
    app = cdk.App(context=ctx)
    env = cdk.Environment(account="111122223333", region="us-east-1")
    return AppStack(app, "TrueMarginApp", data=DataStack(app, "TrueMarginData", env=env), env=env)


@lru_cache(maxsize=4)
def templates(**ctx) -> dict:
    s = stack_with(**ctx)
    return {"app": Template.from_stack(s).to_json()["Resources"],
            "switch": Template.from_stack(s.agent_switch).to_json()["Resources"],
            "comms": Template.from_stack(s.comms_stack).to_json()["Resources"]}


def nested() -> dict:
    return templates()["switch"]


def by_type(res: dict, kind: str) -> dict:
    return {k: r["Properties"] for k, r in res.items() if r["Type"] == kind}


def one(res: dict, kind: str) -> dict:
    [p] = by_type(res, kind).values()
    return p


@lru_cache(maxsize=1)
def flow() -> dict:
    return asl.definition_from_template({"Resources": nested()}, "Drain")


# ---- the flag -------------------------------------------------------------------------------------

def test_the_flag_is_one_feature_flag_deployed_off_all_at_once():
    res = nested()
    assert one(res, "AWS::AppConfig::Application")["Name"] == sw.APP_NAME
    assert one(res, "AWS::AppConfig::Environment")["Name"] == sw.ENV_NAME
    prof = one(res, "AWS::AppConfig::ConfigurationProfile")
    assert (prof["Name"], prof["Type"], prof["LocationUri"]) == (sw.PROFILE_NAME, "AWS.AppConfig.FeatureFlags", "hosted")
    v = one(res, "AWS::AppConfig::HostedConfigurationVersion")
    assert v["ContentType"] == "application/json" and json.loads(v["Content"]) == switch.hosted_content(False)
    s = one(res, "AWS::AppConfig::DeploymentStrategy")
    assert (s["DeploymentDurationInMinutes"], s["GrowthFactor"], s["FinalBakeTimeInMinutes"]) == (0, 100, 0)
    d = one(res, "AWS::AppConfig::Deployment")
    assert d["ConfigurationVersion"] == {"Ref": next(iter(by_type(res, "AWS::AppConfig::HostedConfigurationVersion")))}


def test_deploying_with_agent_drain_on_writes_on_and_why():
    v = one(templates(agent_drain="on")["switch"], "AWS::AppConfig::HostedConfigurationVersion")
    assert json.loads(v["Content"])["values"][switch.FLAG] == {"enabled": True,
                                                               "reason": "deployed with -c agent_drain=on"}


def _fn(res: dict, name: str) -> tuple[str, dict]:
    return next((k, r["Properties"]) for k, r in res.items()
                if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == name)


def _statements(res: dict, role_id: str) -> list[dict]:
    return [st for r in res.values() if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"]["Roles"]
            for st in r["Properties"]["PolicyDocument"]["Statement"]]


def _acts(st) -> list[str]:
    return st["Action"] if isinstance(st["Action"], list) else [st["Action"]]


def test_the_five_lambdas_that_start_agents_are_wired_to_read_the_flag_and_only_that():
    t = templates()
    for name in AGENT_STARTERS:
        res = t["comms"] if "comms" in name else t["app"]
        _, fn = _fn(res, name)
        env = fn["Environment"]["Variables"]
        assert {"AGENT_SWITCH_APP", "AGENT_SWITCH_ENV", "AGENT_SWITCH_PROFILE"} <= set(env), name
        role = fn["Role"]["Fn::GetAtt"][0]
        reads = [st for st in _statements(res, role) if any(a.startswith("appconfig:") for a in _acts(st))]
        assert len(reads) == 1 and sorted(_acts(reads[0])) == sorted(sw.READ_ACTIONS), name
        assert "configuration/" in json.dumps(reads[0]["Resource"]), name      # one profile, not appconfig:*
    # and nothing else starts an agent: day 29 wires exactly these
    wired = {r["Properties"]["FunctionName"] for res in t.values() for r in res.values()
             if r["Type"] == "AWS::Lambda::Function" and "AGENT_SWITCH_APP" in
             (r["Properties"].get("Environment") or {}).get("Variables", {})}
    assert wired == set(AGENT_STARTERS) | {"truemargin-agent-drain"}


def test_the_drain_lambda_reads_the_flag_and_the_database_and_nothing_else():
    res = nested()
    _, fn = _fn(res, "truemargin-agent-drain")
    assert fn["Timeout"] == 60
    acts = {a for st in _statements(res, fn["Role"]["Fn::GetAtt"][0]) for a in _acts(st)}
    assert set(sw.READ_ACTIONS) <= acts
    assert not {a for a in acts if a.split(":")[0] in ("bedrock-agentcore", "bedrock", "ses", "states", "lambda",
                                                       "s3", "sns")}
    assert not {a for a in acts if a.startswith("appconfig:") and a not in sw.READ_ACTIONS}


# ---- the drain workflow, walked -------------------------------------------------------------------

def test_the_workflow_is_valid_bounded_traced_and_swept_every_15_minutes():
    assert asl.validate(flow()) == []
    sm = one(nested(), "AWS::StepFunctions::StateMachine")
    assert sm["StateMachineName"] == sw.STATE_MACHINE_NAME and sm["StateMachineType"] == "STANDARD"
    assert sm["TracingConfiguration"] == {"Enabled": True} and sm["LoggingConfiguration"]["Level"] == "ERROR"
    assert flow()["TimeoutSeconds"] == 1800
    for name, st in flow()["States"].items():
        if st["Type"] == "Task":
            assert st["TimeoutSeconds"] == 90, name
    rule = one(nested(), "AWS::Events::Rule")
    assert rule["ScheduleExpression"] == "rate(15 minutes)"
    assert rule["Targets"][0]["Arn"] == {"Ref": next(iter(by_type(nested(), "AWS::StepFunctions::StateMachine")))}


class Inbox:
    """Stubs for the workflow's tasks, backed by the same handoff rules the Lambda applies: one held
    exception per taxonomy type, in every open status an agent can leave it in."""

    def __init__(self, drained: bool, statuses=("open", "waiting", "proposed")):
        self.drained, self.log = drained, []
        self.rows = {}
        for n, t in enumerate(taxonomy.TYPES, start=1):
            self.rows[n] = {"id": n, "type": t.code, "status": statuses[n % len(statuses)], "owner_role": t.owner,
                            "evidence": {"document_id": n}, "last_actor_kind": "agent",
                            "last": {"actor": "agent:triage", "details": {"evidence": [f"variance:{n}"]}}}

    def tasks(self):
        def read(p):
            assert p == {"action": "switch"}
            return {"drained": self.drained, "reason": "game day" if self.drained else ""}

        def find(p):
            assert p == {"action": "find", "reason": "game day"}
            return {"items": [{"exceptionId": r["id"], "type": r["type"], "status": r["status"],
                               "ownerRole": r["owner_role"], "reason": p["reason"]}
                              for r in self.rows.values() if r["last_actor_kind"] == "agent"]}

        def hand(p):
            assert p["action"] == "handoff" and p["reason"] == "game day"
            row = self.rows[p["exceptionId"]]
            plan = handoff.plan(row, row["last"], p["reason"])
            for ev in plan["events"]:
                lifecycle.check(row, ev, handoff.ACTOR)
                if ev.action == "withdraw":
                    row["status"] = "open"
            row.update(owner_role=plan["owner"], last_actor_kind="system", evidence_kept=plan["evidence"])
            self.log.append(p["exceptionId"])
            return {"exceptionId": p["exceptionId"], "owner": plan["owner"], "changed": True,
                    "evidence": plan["evidence"], "status": row["status"]}

        def verify(p):
            assert p["action"] == "verify"
            ids = [h["exceptionId"] for h in p["held"]]
            unowned = handoff.unowned([self.rows[i] for i in ids])
            return {"unowned": unowned, "allOwned": not unowned}
        return {"Read the switch": read, "Find what agents hold": find, "Hand it to its owner": hand,
                "Check every one has an owner": verify}


def test_with_drain_off_the_workflow_reads_the_switch_and_stops():
    trace = []
    inbox = Inbox(drained=False)
    asl.run(flow(), {}, inbox.tasks(), trace=trace)
    assert trace == ["Read the switch", "Drained?", "Agents are running"]
    assert inbox.log == []


def test_in_drain_mode_every_exception_type_reaches_a_person_queue_with_an_owner():
    trace = []
    inbox = Inbox(drained=True)
    out = asl.run(flow(), {}, inbox.tasks(), trace=trace)
    assert trace[:4] == ["Read the switch", "Drained?", "Find what agents hold", "Each held exception"]
    assert trace[-3:] == ["Check every one has an owner", "Anyone left?", "All with people"]
    assert sorted(inbox.log) == sorted(inbox.rows) and len(inbox.log) == len(taxonomy.TYPES)
    for n, t in enumerate(taxonomy.TYPES, start=1):
        row = inbox.rows[n]
        assert row["owner_role"] == t.owner and row["owner_role"] in taxonomy.ROLES, t.code
        assert row["status"] in ("open", "waiting"), t.code             # nothing proposed by an agent is left
        assert f"variance:{n}" in row["evidence_kept"], t.code          # the agent's evidence goes with it
    assert {h["owner"] for h in out["handed"]} == set(taxonomy.ROLES)
    assert out["check"] == {"unowned": [], "allOwned": True}


def test_an_exception_still_with_an_agent_fails_the_run_loudly():
    inbox = Inbox(drained=True)
    tasks = inbox.tasks()
    tasks["Hand it to its owner"] = lambda p: {"exceptionId": p["exceptionId"], "changed": False}  # a bug, say
    trace = []
    with pytest.raises(asl.ExecutionFailed):
        asl.run(flow(), {}, tasks, trace=trace)
    assert trace[-2:] == ["Anyone left?", "One is still with an agent"]


# ---- who may pull it, who may restore it ----------------------------------------------------------

def _managed(name: str) -> list[dict]:
    p = next(r["Properties"] for r in nested().values()
             if r["Type"] == "AWS::IAM::ManagedPolicy" and r["Properties"].get("ManagedPolicyName") == name)
    assert not p.get("Roles") and not p.get("Users") and not p.get("Groups")    # attached by an admin, to people
    return p["PolicyDocument"]["Statement"]


def _may(sts, action) -> list[dict]:
    return [st for st in sts if any(fnmatchcase(action, a) for a in _acts(st))]


def test_the_stop_policy_can_stop_and_drain_but_never_undo_or_start_an_agent():
    sts = _managed(sw.STOP_POLICY_NAME)
    assert _may(sts, "bedrock-agentcore:CreatePolicy") and _may(sts, "appconfig:StartDeployment")
    assert _may(sts, "states:StartExecution")
    for a in ("bedrock-agentcore:DeletePolicy", "bedrock-agentcore:UpdatePolicy", "bedrock-agentcore:UpdateGateway",
              "bedrock-agentcore:InvokeAgentRuntime", "appconfig:DeleteHostedConfigurationVersion",
              "appconfig:StopDeployment"):
        assert not _may(sts, a), a
    assert {a for st in sts if st["Resource"] == "*" for a in _acts(st)} == {
        "bedrock-agentcore:ListPolicies", "bedrock-agentcore:GetPolicy", "bedrock-agentcore:GetGateway"}


def test_the_restart_policy_needs_mfa_and_cannot_add_a_policy():
    sts = _managed(sw.RESTART_POLICY_NAME)
    for st in sts:
        assert st["Condition"] == {"Bool": {"aws:MultiFactorAuthPresent": "true"}}
    assert _may(sts, "bedrock-agentcore:DeletePolicy") and not _may(sts, "bedrock-agentcore:CreatePolicy")
    assert "/policy/*" in json.dumps(_may(sts, "bedrock-agentcore:DeletePolicy")[0]["Resource"])


# ---- the stop on day 23's engine ------------------------------------------------------------------

def _policies(res) -> dict:
    return {p["Name"]: p for p in by_type(res, "AWS::BedrockAgentCore::Policy").values()}


def _gateway(res, name) -> dict:
    return next(p for p in by_type(res, "AWS::BedrockAgentCore::Gateway").values() if p["Name"] == name)


def test_by_default_only_triage_has_the_engine_and_no_stop_is_deployed():
    t = templates()
    assert set(_policies(t["app"])) == set(fleet.GATEWAYS["triage"].base)
    assert "PolicyEngineConfiguration" not in _gateway(t["comms"], "truemargin-supplier-comms")
    assert "PolicyEngineConfiguration" not in _gateway(t["app"], "truemargin-reviewer")
    assert stack_with().agent_stop.attached == ["triage"]


def test_all_gateways_share_the_engine_in_enforce_with_permits_for_exactly_their_tools():
    t = templates(agent_switch_gateways="all")
    [eid] = by_type(t["app"], "AWS::BedrockAgentCore::PolicyEngine")
    rv = _gateway(t["app"], "truemargin-reviewer")
    assert rv["PolicyEngineConfiguration"] == {"Arn": {"Fn::GetAtt": [eid, "PolicyEngineArn"]}, "Mode": "ENFORCE"}
    cm = _gateway(t["comms"], "truemargin-supplier-comms")
    assert cm["PolicyEngineConfiguration"]["Mode"] == "ENFORCE"
    assert "PolicyEngineArn" in json.dumps(cm["PolicyEngineConfiguration"]["Arn"])
    pol = _policies(t["app"])
    assert set(pol) == set(fleet.GATEWAYS["triage"].base) | {"supplier_comms_tools", "reviewer_tools"}
    for name in ("supplier_comms_tools", "reviewer_tools"):
        assert pol[name]["ValidationMode"] == "FAIL_ON_ANY_FINDINGS"
        assert pol[name]["PolicyEngineId"] == {"Fn::GetAtt": [eid, "PolicyEngineId"]}
    # day 23's triage mode is left as day 23 deployed it
    assert _gateway(t["app"], "truemargin-triage")["PolicyEngineConfiguration"]["Mode"] == "LOG_ONLY"
    # each Gateway role may now ask the engine, about its own Gateway
    for res, gw, name in ((t["app"], rv, "truemargin-reviewer"), (t["comms"], cm, "truemargin-supplier-comms")):
        role = gw["RoleArn"]["Fn::GetAtt"][0]
        [st] = [st for st in _statements(res, role) if "bedrock-agentcore:AuthorizeAction" in _acts(st)]
        assert sorted(_acts(st)) == sorted(sw.POLICY_ACTIONS)
        assert f":gateway/{name}-*" in json.dumps(st["Resource"])


def test_deploying_the_stop_adds_one_forbid_per_attached_gateway_and_puts_triage_in_enforce():
    t = templates(agent_switch_gateways="all", agent_stop="on")
    pol = _policies(t["app"])
    for key in fleet.GATEWAYS:
        p = pol[fleet.stop_policy_name(key)]
        text = "".join(x for x in p["Definition"]["Cedar"]["Statement"]["Fn::Join"][1] if isinstance(x, str))
        assert text == fleet.stop_statement().replace("{{gateway}}", "")
    assert _gateway(t["app"], "truemargin-triage")["PolicyEngineConfiguration"]["Mode"] == "ENFORCE"
    only_triage = _policies(templates(agent_stop="on")["app"])
    assert [n for n in only_triage if n.startswith("stop_")] == ["stop_triage"]


def test_a_mode_that_is_not_known_is_refused():
    with pytest.raises(ValueError, match="agent_switch_gateways must be one of triage, all"):
        stack_with(agent_switch_gateways="some")


def test_the_app_stack_stays_under_cloudformations_limit_in_every_mode():
    for ctx in ({}, {"agent_switch_gateways": "all", "agent_stop": "on"}):
        assert len(templates(**ctx)["app"]) < 500, ctx


def test_the_reviewer_tools_the_fleet_knows_are_the_ones_day_5_deploys():
    from truemargin_stack import reviewer
    assert [t.name for t in reviewer.TOOLS] == [t.name for t in fleet.REVIEWER_TOOLS]
    for cdk_tool, ours in zip(reviewer.TOOLS, fleet.REVIEWER_TOOLS):
        assert sorted(cdk_tool.input_schema.properties) == sorted(ours.properties)
        assert tuple(cdk_tool.input_schema.required) == ours.required
    assert reviewer.TARGET_NAME == fleet.REVIEWER_TARGET
