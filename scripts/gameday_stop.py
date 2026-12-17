#!/usr/bin/env python3
"""Day 29: the game day. Pull the agent switch, prove it holds, put it back, prove that holds too.

    stop      one person: add stop_<gateway> to the policy engine, turn drain on with a reason,
              start the drain sweep
    check     every agent tool call is denied (Cedar, evaluated on the policies the engine holds now),
              every engine that holds the stop is in ENFORCE, drain reads on, and every exception an
              agent held is with an owner, including one raised after the stop
    restart   two different people, one the controller, and RESTART_CHECKS true: delete exactly the
              stop policies, turn drain off
    check     the policies are the base set again and decide exactly as before; drain reads off

    python3 scripts/gameday_stop.py --dry-run --stopped-by ana:ops --reason "game day" \\
        --restart-by sam:controller --approved-by lee:ap_clerk --check cause_known --check evals_pass

--dry-run runs against an in-memory copy of the fleet and calls nothing. Without it, it uses boto3
with whatever credentials the person running it has (the truemargin-agent-stop and -restart IAM
policies), and --phase stop runs the stop half alone at 3 a.m. Do it on a calm day first.
Exit status 0 only when every check passed.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cedarpy  # noqa: E402

from truemargin.agent_switch import fleet, handoff, switch  # noqa: E402
from truemargin.exceptions import taxonomy  # noqa: E402
from truemargin.triage import cedar  # noqa: E402

ACCOUNT_ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/{name}-fake000001"


# ---- checks that do not care which world they run in --------------------------------------------

def sample_input(tool) -> dict:
    out = {}
    for k, p in tool.properties.items():
        out[k] = {"integer": 2, "string": "x", "boolean": False, "array": ["x"], "object": {}}[p["type"]]
    return out


def decisions(gateway: str, arn: str, policy_text: str) -> dict[str, str]:
    """Every tool of that gateway, called by a principal of the type its authorizer produces."""
    g = fleet.GATEWAYS[gateway]
    principal = f'AgentCore::{g.principal}::"gameday"'
    entities = [{"uid": {"type": f"AgentCore::{g.principal}", "id": "gameday"}, "attrs": {"id": "gameday"},
                 "parents": []},
                {"uid": {"type": "AgentCore::Gateway", "id": arn}, "attrs": {}, "parents": []}]
    out = {}
    for t in g.tools:
        req = {"principal": principal, "action": f'AgentCore::Action::"{cedar.action(t)}"',
               "resource": f'AgentCore::Gateway::"{arn}"', "context": {"input": sample_input(t)}}
        out[t.name] = cedarpy.is_authorized(req, policy_text, entities, schema=fleet.schema()).decision.value
    return out


def check_stopped(world, report: list[str]) -> bool:
    ok = True
    for key, g in world.gateways().items():
        if not g["engine"]:
            report.append(f"  {key}: no policy engine, so Cedar can't stop it; only drain does")
            continue
        ds = decisions(key, g["arn"], world.policy_text(key))
        allowed = sorted(n for n, d in ds.items() if d != "Deny")
        if allowed:
            ok = False
            report.append(f"  FAIL {key}: still allows {', '.join(allowed)}")
        else:
            report.append(f"  ok   {key}: all {len(ds)} tools denied by the policies it holds")
        if g["mode"] != "ENFORCE":
            ok = False
            report.append(f"  FAIL {key}: its engine is in {g['mode']}; the Deny is logged and the call goes through")
    on, reason = world.read_drain()
    report.append(f"  {'ok  ' if on else 'FAIL'} drain reads {'on' if on else 'off'}" + (f" ({reason})" if on else ""))
    ok = ok and on
    late = world.raise_exception("unclassified")       # the checks keep raising exceptions during a stop
    swept = world.sweep()
    if swept["unowned"]:
        ok = False
        report.append(f"  FAIL still with an agent or nobody: {swept['unowned']}")
    else:
        report.append(f"  ok   {swept['handed']} exceptions handed to owners, none left with an agent")
    owner = world.owner_of(late)
    report.append(f"  {'ok  ' if owner in taxonomy.ROLES else 'FAIL'} an exception raised during the stop "
                  f"went to {owner}")
    return ok and owner in taxonomy.ROLES


def check_running(world, base: dict[str, dict[str, str]], report: list[str]) -> bool:
    ok = True
    for key, g in world.gateways().items():
        if not g["engine"]:
            continue
        names = world.policy_names(key)
        if fleet.stop_policy_name(key) in names:
            ok = False
            report.append(f"  FAIL {key}: the stop policy is still there")
        now = decisions(key, g["arn"], world.policy_text(key))
        same = now == base[key]
        ok = ok and same
        report.append(f"  {'ok  ' if same else 'FAIL'} {key}: decides exactly as before the stop")
    on, _ = world.read_drain()
    report.append(f"  {'ok  ' if not on else 'FAIL'} drain reads {'on' if on else 'off'}")
    return ok and not on


def person(spec: str) -> switch.Person:
    pid, _, roles = spec.partition(":")
    return switch.Person(pid, tuple(r for r in roles.split("+") if r))


def run(world, args, out=print) -> int:
    report: list[str] = []
    base = {k: decisions(k, g["arn"], world.policy_text(k)) for k, g in world.gateways().items() if g["engine"]}
    stopped_by = person(args.stopped_by)
    refused = switch.stop_refusals(stopped_by, args.reason)
    if refused:
        out("refused: " + "; ".join(refused))
        return 2
    report.append(f"stop, by {stopped_by.id}: {args.reason}")
    for key, g in world.gateways().items():
        if g["engine"]:
            world.add_stop(key)
    world.set_drain(True, args.reason)
    report.append("check, agents stopped")
    passed = check_stopped(world, report)
    if args.phase == "stop":
        out("\n".join(report))
        return 0 if passed else 1

    req, appr = person(args.restart_by or ""), person(args.approved_by or "")
    checks = {c: True for c in args.check}
    checks["gateways_enforce"] = all(g["mode"] == "ENFORCE" for g in world.gateways().values() if g["engine"])
    checks["backlog_owned"] = not world.sweep()["unowned"]
    refused = switch.restart_refusals(req, appr, checks)
    if refused:
        report.append("restart refused, agents stay stopped:")
        report.extend(f"  {r}" for r in refused)
        out("\n".join(report))
        return 1
    report.append(f"restart, by {req.id}, approved by {appr.id}")
    for key, g in world.gateways().items():
        if g["engine"]:
            world.remove_stop(key)
    world.set_drain(False, "")
    report.append("check, agents running")
    passed = check_running(world, base, report) and passed
    report.append("PASSED" if passed else "FAILED: fix what failed, then run the game day again")
    out("\n".join(report))
    return 0 if passed else 1


# ---- the dry-run world --------------------------------------------------------------------------

class FakeWorld:
    """The fleet in memory: engines with policies, the flag, and an inbox where agents hold one
    exception of every type. Nothing leaves the process."""

    def __init__(self, modes: dict[str, str | None]):
        self._gw = {}
        for key, g in fleet.GATEWAYS.items():
            arn = ACCOUNT_ARN.format(name=g.name)
            mode = modes.get(key)
            self._gw[key] = {"arn": arn, "engine": mode is not None, "mode": mode,
                             "policies": dict(fleet.policy_set(key, arn, stop=False)) if mode else {}}
        self.drain = (False, "")
        self.inbox: dict[int, dict] = {}
        statuses = ("open", "waiting", "proposed")
        for i, t in enumerate(taxonomy.TYPES, start=1):
            self.inbox[i] = {"id": i, "type": t.code, "status": statuses[i % 3], "owner_role": t.owner,
                             "evidence": {"document_id": i}, "last_actor_kind": "agent",
                             "last": {"actor": "agent:triage", "details": {"evidence": [f"exception:{i}"]}}}
        self.inbox[len(self.inbox) + 1] = {"id": len(self.inbox) + 1, "type": "match.price",
                                           "status": "awaiting_approval", "owner_role": "ap_clerk",
                                           "evidence": {}, "last_actor_kind": "system", "last": None}
        self.calls: list[str] = []

    def gateways(self):
        return {k: {kk: v[kk] for kk in ("arn", "engine", "mode")} for k, v in self._gw.items()}

    def policy_names(self, key):
        return list(self._gw[key]["policies"])

    def policy_text(self, key):
        return fleet.as_text(list(self._gw[key]["policies"].items()))

    def add_stop(self, key):
        self.calls.append(f"CreatePolicy {fleet.stop_policy_name(key)}")
        g = self._gw[key]
        g["policies"][fleet.stop_policy_name(key)] = cedar.render(fleet.stop_statement(), g["arn"])

    def remove_stop(self, key):
        self.calls.append(f"DeletePolicy {fleet.stop_policy_name(key)}")
        self._gw[key]["policies"].pop(fleet.stop_policy_name(key), None)

    def set_drain(self, on, reason):
        self.calls.append(f"StartDeployment drain={'on' if on else 'off'}")
        self.drain = (on, reason)

    def read_drain(self):
        return self.drain

    def raise_exception(self, type_code):
        i = max(self.inbox) + 1
        self.inbox[i] = {"id": i, "type": type_code, "status": "open", "owner_role": taxonomy.BY_CODE[type_code].owner,
                         "evidence": {}, "last_actor_kind": "system", "last": None}
        return i

    def owner_of(self, i):
        return self.inbox[i]["owner_role"]

    def sweep(self):
        self.calls.append("StartExecution truemargin-agent-drain")
        if not self.drain[0]:
            return {"handed": 0, "unowned": []}
        handed = 0
        for row in self.inbox.values():
            if row["last_actor_kind"] != "agent":
                continue
            p = handoff.plan(row, row["last"], self.drain[1])
            for ev in p["events"]:
                if ev.action == "withdraw":
                    row["status"] = "open"
            if p["events"]:
                row.update(owner_role=p["owner"], last_actor_kind="system", handed=p["evidence"])
                handed += 1
        return {"handed": handed, "unowned": handoff.unowned(list(self.inbox.values()))}


# ---- the real world -----------------------------------------------------------------------------

class AwsWorld:                                     # pragma: no cover - needs AWS; not run in tests
    """boto3 against the deployed stack. Gateways and the engine are found by name."""

    def __init__(self, region: str):
        import boto3
        self.ac = boto3.client("bedrock-agentcore-control", region_name=region)
        self.appconfig = boto3.client("appconfig", region_name=region)
        self.sfn = boto3.client("stepfunctions", region_name=region)
        self.region = region
        self._gw = {}
        items = self.ac.list_gateways()["items"]
        for key, g in fleet.GATEWAYS.items():
            found = next(x for x in items if x["name"] == g.name)
            full = self.ac.get_gateway(gatewayIdentifier=found["gatewayId"])
            pec = full.get("policyEngineConfiguration") or {}
            self._gw[key] = {"arn": full["gatewayArn"], "engine": bool(pec), "mode": pec.get("mode"),
                             "engine_id": pec.get("arn", "").rsplit("/", 1)[-1]}
        self._app = self._find(self.appconfig.list_applications()["Items"], "truemargin-agents")
        self._env = self._find(self.appconfig.list_environments(ApplicationId=self._app)["Items"], "live")
        self._profile = self._find(self.appconfig.list_configuration_profiles(ApplicationId=self._app)["Items"],
                                   "agent-switch")
        self._strategy = self._find(self.appconfig.list_deployment_strategies()["Items"],
                                    "truemargin-agent-switch-now")

    @staticmethod
    def _find(items, name):
        return next(x["Id"] for x in items if x["Name"] == name)

    def gateways(self):
        return {k: {kk: v[kk] for kk in ("arn", "engine", "mode")} for k, v in self._gw.items()}

    def _policies(self, key):
        out = []
        for p in self.ac.list_policies(policyEngineId=self._gw[key]["engine_id"])["policies"]:
            full = self.ac.get_policy(policyEngineId=self._gw[key]["engine_id"], policyId=p["policyId"])
            stmt = full["definition"]["cedar"]["statement"]
            if f'"{self._gw[key]["arn"]}"' in stmt:          # one engine, several gateways: keep this one's
                out.append((full["name"], full["policyId"], stmt))
        return out

    def policy_names(self, key):
        return [n for n, _, _ in self._policies(key)]

    def policy_text(self, key):
        return fleet.as_text([(n, s) for n, _, s in self._policies(key)])

    def add_stop(self, key):
        if fleet.stop_policy_name(key) in self.policy_names(key):
            return
        self.ac.create_policy(policyEngineId=self._gw[key]["engine_id"], name=fleet.stop_policy_name(key),
                              description="Day 29: the stop", validationMode="FAIL_ON_ANY_FINDINGS",
                              definition={"cedar": {"statement": cedar.render(fleet.stop_statement(),
                                                                              self._gw[key]["arn"])}})

    def remove_stop(self, key):
        for name, pid, _ in self._policies(key):
            if name == fleet.stop_policy_name(key):
                self.ac.delete_policy(policyEngineId=self._gw[key]["engine_id"], policyId=pid)

    def set_drain(self, on, reason):
        v = self.appconfig.create_hosted_configuration_version(
            ApplicationId=self._app, ConfigurationProfileId=self._profile, ContentType="application/json",
            Content=json.dumps(switch.hosted_content(on, reason)).encode())["VersionNumber"]
        self.appconfig.start_deployment(ApplicationId=self._app, EnvironmentId=self._env,
                                        ConfigurationProfileId=self._profile, ConfigurationVersion=str(v),
                                        DeploymentStrategyId=self._strategy, Description=reason[:256])

    def read_drain(self):
        import boto3
        data = boto3.client("appconfigdata", region_name=self.region)
        tok = data.start_configuration_session(ApplicationIdentifier=self._app, EnvironmentIdentifier=self._env,
                                               ConfigurationProfileIdentifier=self._profile)["InitialConfigurationToken"]
        body = data.get_latest_configuration(ConfigurationToken=tok)["Configuration"].read()
        return switch.drained(body), switch.reason(body)

    def raise_exception(self, type_code):
        return None                                  # the deployed checks raise them; the sweep sees them

    def owner_of(self, i):
        return taxonomy.BY_CODE["unclassified"].owner

    def sweep(self):
        arn = next(m["stateMachineArn"] for m in self.sfn.list_state_machines()["stateMachines"]
                   if m["name"] == "truemargin-agent-drain")
        ex = self.sfn.start_execution(stateMachineArn=arn)["executionArn"]
        while (d := self.sfn.describe_execution(executionArn=ex))["status"] == "RUNNING":
            time.sleep(2)
        out = json.loads(d.get("output") or "{}")
        return {"handed": len(out.get("handed") or []),
                "unowned": (out.get("check") or {}).get("unowned", []) if d["status"] == "SUCCEEDED" else ["?"]}


def parse(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="in-memory fleet; calls nothing")
    ap.add_argument("--phase", choices=("all", "stop"), default="all")
    ap.add_argument("--stopped-by", required=True, help="id:role, like ana:ops")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--restart-by", help="id:role[+role], like sam:controller")
    ap.add_argument("--approved-by")
    ap.add_argument("--check", action="append", default=[], choices=("cause_known", "evals_pass"))
    ap.add_argument("--mode", action="append", default=[], metavar="GATEWAY=ENFORCE|LOG_ONLY|none",
                    help="dry run only: how each engine is attached (default: as deployed by default)")
    ap.add_argument("--region", default="us-east-1")
    return ap.parse_args(argv)


DEFAULT_MODES = {"triage": "LOG_ONLY", "supplier_comms": None, "document_reviewer": None}


def main(argv=None, out=print) -> int:
    args = parse(argv)
    if args.dry_run:
        modes = dict(DEFAULT_MODES)
        for m in args.mode:
            k, _, v = m.partition("=")
            modes[k] = None if v == "none" else v
        world = FakeWorld(modes)
    else:                                           # pragma: no cover
        world = AwsWorld(args.region)
    return run(world, args, out)


if __name__ == "__main__":
    sys.exit(main())
