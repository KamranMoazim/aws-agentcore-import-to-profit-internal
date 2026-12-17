"""Day 29: the drain flag, who may pull and restore the switch, what drain does to an exception an
agent held, the three places that start agents, and the game day in dry-run mode."""
import io
import json
from datetime import datetime, timezone
import sys
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from db import agent_switch_aws
from truemargin.agent_switch import handoff, switch
from truemargin.exceptions import lifecycle, taxonomy

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import gameday_stop  # noqa: E402


# ---- the flag -------------------------------------------------------------------------------------

def served(drain: bool, reason: str = "") -> bytes:
    """What GetLatestConfiguration returns for a feature-flags profile: values only, by flag name."""
    return json.dumps(switch.hosted_content(drain, reason)["values"]).encode()


def test_the_flag_document_is_one_flag_off_by_default_with_its_reason():
    doc = switch.hosted_content(False)
    assert list(doc["flags"]) == [switch.FLAG] and doc["values"] == {switch.FLAG: {"enabled": False, "reason": ""}}
    assert switch.drained(served(False)) is False
    assert switch.drained(served(True, "triage proposed debit notes for paid invoices")) is True
    assert switch.reason(served(True, "  why  ")) == "why"


@pytest.mark.parametrize("body", [b"", b"not json", b"{}", b'{"drain_agents": {}}', b'{"other": {"enabled": false}}',
                                  b'{"drain_agents": {"enabled": "no"}}', None, b"[]"])
def test_anything_unreadable_counts_as_drained(body):
    assert switch.drained(body) is True


@given(st.text(max_size=500))
def test_a_reason_of_any_length_fits_the_flags_constraint(reason):
    doc = switch.hosted_content(True, reason)
    assert len(doc["values"][switch.FLAG]["reason"]) <= 300
    assert switch.drained(json.dumps(doc["values"])) is True


# ---- who may pull it, who may restore it ----------------------------------------------------------

ANA, MEI, SAM, BOT = (switch.Person("ana", ("ap_clerk",)), switch.Person("mei", ("buyer",)),
                      switch.Person("sam", ("controller",)), switch.Person("svc", ()))
ALL_CHECKS = {c: True for c in switch.RESTART_CHECKS}


def test_any_one_person_on_the_inbox_may_stop_with_a_reason():
    for p in (ANA, MEI, SAM, switch.Person("ola", ("ops",))):
        assert switch.stop_refusals(p, "the agent proposed a debit note twice") == []
    assert switch.stop_refusals(BOT, "x") == ["only someone who works the inbox may stop the agents"]
    assert switch.stop_refusals(ANA, "  ") == ["say why, in a sentence; it goes on every exception the drain hands over"]


def test_a_restart_takes_two_people_one_the_controller_and_every_check():
    assert switch.restart_refusals(SAM, ANA, ALL_CHECKS) == []
    assert switch.restart_refusals(ANA, SAM, ALL_CHECKS) == []
    assert "a restart takes two different people" in switch.restart_refusals(SAM, SAM, ALL_CHECKS)
    assert switch.restart_refusals(ANA, MEI, ALL_CHECKS) == ["one of the two must be the controller"]
    assert "svc does not work the inbox" in switch.restart_refusals(SAM, BOT, ALL_CHECKS)
    for name, why in switch.RESTART_CHECKS.items():
        assert switch.restart_refusals(SAM, ANA, {**ALL_CHECKS, name: False}) == [f"not yet: {why}"]
        assert switch.restart_refusals(SAM, ANA, {k: v for k, v in ALL_CHECKS.items() if k != name}) == \
            [f"not yet: {why}"]
    assert switch.restart_refusals(SAM, ANA, {**ALL_CHECKS, "evals_pass": "yes"}) != []   # true, not truthy


# ---- what drain does to an exception --------------------------------------------------------------

def held(type_code: str, status: str, owner: str | None = None, ev=None) -> dict:
    return {"id": 7, "type": type_code, "status": status, "owner_role": owner or taxonomy.BY_CODE[type_code].owner,
            "evidence": ev if ev is not None else {"document_id": 3, "po_number": "PO-1042"},
            "last_actor_kind": "agent"}


NOW = datetime(2026, 12, 17, 15, tzinfo=timezone.utc)
AGENT_SAID = {"actor": "agent:triage", "details": {"evidence": ["variance:3", "document:3", "variance:3"]}}


@pytest.mark.parametrize("t", taxonomy.TYPES, ids=lambda t: t.code)
@pytest.mark.parametrize("status", ["open", "waiting", "proposed"])
def test_every_type_goes_to_its_owner_with_its_evidence_and_the_lifecycle_allows_each_step(t, status):
    row = held(t.code, status)
    p = handoff.plan(row, AGENT_SAID, "the agent cited a stale invoice")
    assert p["owner"] == t.owner and p["owner"] in taxonomy.ROLES
    assert p["evidence"] == ["document_id:3", "po_number:PO-1042", "variance:3", "document:3"]
    assert [e.action for e in p["events"]] == (["withdraw", "comment"] if status == "proposed" else ["comment"])
    for ev in p["events"]:                         # the system actor may do exactly these, from this status
        lifecycle.check(row, ev, handoff.ACTOR)
        row = {**row, **lifecycle.apply(row, ev, handoff.ACTOR, NOW)}
    assert row["status"] == ("open" if status == "proposed" else status)
    note = p["events"][-1]
    assert f"it is with {t.owner} now" in note.note and "the agent cited a stale invoice" in note.note
    assert note.details == {"drain": True, "owner": t.owner, "evidence": p["evidence"], "agent": "agent:triage"}


def test_awaiting_approval_and_closed_are_left_alone():
    for status in ("awaiting_approval", "resolved", "dismissed"):
        p = handoff.plan(held("match.quantity_short", status), AGENT_SAID, "x")
        assert p["events"] == [] and p["skipped"] == status


def test_an_owner_that_is_not_a_role_falls_back_to_the_types_owner_never_nobody():
    assert handoff.owner_of(held("vendor_bank_change", "open", owner="agent:triage")) == "controller"
    assert handoff.owner_of({"type": "nonsense", "owner_role": None}) == "ops"
    assert handoff.owner_of({"type": None, "owner_role": ""}) == "ops"


def test_unowned_means_open_and_still_with_an_agent_or_without_a_role():
    rows = [{**held("match.quantity_short", "open"), "id": 1, "last_actor_kind": "system"},
            {**held("match.quantity_short", "open"), "id": 2},
            {**held("match.quantity_short", "proposed", owner="nobody"), "id": 3, "last_actor_kind": "person"},
            {**held("match.quantity_short", "awaiting_approval"), "id": 4},
            {**held("match.quantity_short", "resolved"), "id": 5}]
    assert handoff.unowned(rows) == [2, 3]


# ---- reading the flag in a Lambda ------------------------------------------------------------------

class FakeAppConfig:
    def __init__(self, bodies):
        self.bodies, self.sessions, self.reads = list(bodies), 0, 0

    def start_configuration_session(self, **kw):
        assert kw["ConfigurationProfileIdentifier"] == "prof" and kw["RequiredMinimumPollIntervalInSeconds"] == 15
        self.sessions += 1
        return {"InitialConfigurationToken": "t0"}

    def get_latest_configuration(self, ConfigurationToken):
        self.reads += 1
        body = self.bodies.pop(0)
        if isinstance(body, Exception):
            raise body
        return {"NextPollConfigurationToken": f"t{self.reads}", "Configuration": io.BytesIO(body)}


@pytest.fixture()
def wired(monkeypatch):
    for k, v in zip(agent_switch_aws.ENV, ("app", "env", "prof")):
        monkeypatch.setenv(k, v)
    agent_switch_aws.reset()
    yield
    agent_switch_aws.reset()


def test_an_unwired_lambda_is_never_drained_and_calls_nothing(monkeypatch):
    for k in agent_switch_aws.ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(agent_switch_aws, "_client", object())   # any call would fail
    assert agent_switch_aws.agents_drained() is False


def test_a_wired_lambda_reads_once_per_poll_interval_and_keeps_the_last_value(wired, monkeypatch):
    fake = FakeAppConfig([served(False), b"", served(True, "game day")])
    monkeypatch.setattr(agent_switch_aws, "_client", fake)
    assert agent_switch_aws.agents_drained(now=100.0) is False
    assert agent_switch_aws.agents_drained(now=110.0) is False and fake.reads == 1     # cached
    assert agent_switch_aws.agents_drained(now=116.0) is False and fake.reads == 2     # empty body: unchanged
    assert agent_switch_aws.agents_drained(now=132.0) is True and fake.sessions == 1
    assert agent_switch_aws.drain_reason() == "game day"


def test_a_wired_lambda_that_cannot_read_the_flag_treats_the_agents_as_drained(wired, monkeypatch):
    fake = FakeAppConfig([RuntimeError("throttled"), served(False)])
    monkeypatch.setattr(agent_switch_aws, "_client", fake)
    assert agent_switch_aws.agents_drained(now=1.0) is True
    assert agent_switch_aws.agents_drained(now=2.0) is False and fake.sessions == 2    # a fresh session


# ---- the three places an agent is started ----------------------------------------------------------

CLAIMS = {"sub": "s-ana", "email": "ana@example.com", "cognito:groups": "[ap_clerk]"}
ROW = {"id": 12, "type": "match.quantity_short", "status": "open", "owner_role": "ap_clerk", "supplier_code": "FSLY"}


def api_event(route, body=None):
    return {"routeKey": route, "pathParameters": {"id": "12"}, "body": json.dumps(body or {}),
            "headers": {"Authorization": "Bearer tok"}, "requestContext": {"authorizer": {"jwt": {"claims": CLAIMS}}}}


class NoLambda:
    def invoke(self, **kw):
        raise AssertionError("drained: no worker may start")


def test_triage_while_drained_refuses_the_ask_and_the_worker_asks_nothing(monkeypatch):
    import lambdas.triage_api.handler as h
    monkeypatch.setattr(h, "_db", object())
    monkeypatch.setattr(h.exceptions_repo, "get", lambda db, i: dict(ROW))
    monkeypatch.setattr(h, "_lambda", NoLambda())
    monkeypatch.setattr(h.agent_switch_aws, "agents_drained", lambda: True)
    r = h.handler(api_event("POST /exceptions/{id}/triage"))
    assert r["statusCode"] == 409 and json.loads(r["body"]) == {"errors": [agent_switch_aws.MESSAGE], "drained": True}
    noted = []
    monkeypatch.setattr(h, "invoke_agent", lambda *a: pytest.fail("the agent was asked while drained"))
    monkeypatch.setattr(h.agent_switch_repo, "note_drained", lambda db, i, agent, by: noted.append((i, agent, by)) or
                        {"drained": True})
    assert h.worker({"exceptionId": 12, "token": "tok", "askedBy": "user:ana"}) == {"drained": True}
    assert noted == [(12, "agent:triage", "user:ana")]


def test_comms_while_drained_refuses_the_ask_and_the_worker_asks_nothing(monkeypatch):
    import lambdas.comms_api.handler as h
    row = {**ROW, "id": 12, "type": "match.quantity_short", "owner_role": "ap_clerk"}
    monkeypatch.setattr(h, "_db", object())
    monkeypatch.setattr(h.exceptions_repo, "get", lambda db, i: dict(row))
    monkeypatch.setattr(h.comms_repo, "letter_facts", lambda db, i, k: {"missing": []})
    monkeypatch.setattr(h, "_lambda", NoLambda())
    monkeypatch.setattr(h.agent_switch_aws, "agents_drained", lambda: True)
    r = h.handler(api_event("POST /exceptions/{id}/letters", {"kind": "debit_note"}))
    assert r["statusCode"] == 409 and json.loads(r["body"])["drained"] is True
    noted = []
    monkeypatch.setattr(h, "invoke_agent", lambda *a: pytest.fail("the agent was asked while drained"))
    monkeypatch.setattr(h.agent_switch_repo, "note_drained", lambda db, i, agent, by: noted.append((i, agent)) or {})
    h.worker({"exceptionId": 12, "kind": "debit_note", "token": "tok", "askedBy": "user:ana"})
    assert noted == [(12, "agent:supplier-comms")]


@pytest.mark.parametrize("drained", [True, False])
def test_the_delay_agent_is_skipped_while_drained_and_the_facts_wait_for_a_person(monkeypatch, drained):
    import lambdas.delay_impact.handler as h
    seen = {}

    def explain(db, delay_id, ref, shop, agent):
        seen["agent"] = agent
        return {"impactId": 1, "status": "computed" if agent is None else "drafted",
                "facts": {"impact": {"lateOrders": []}}}
    monkeypatch.setattr(h.delay_service, "explain", explain)
    monkeypatch.setenv("AGENT_RUNTIME_ARN", "arn:aws:bedrock-agentcore:us-east-1:1:runtime/delay")
    monkeypatch.delenv("SHOPIFY_SECRET_ARN", raising=False)
    monkeypatch.setattr(h.agent_switch_aws, "agents_drained", lambda: drained)
    out = h.handler({"detail": {"shipmentRef": "SHP-1042", "delayId": 4}}, db=object())
    assert (seen["agent"] is None) is drained
    assert out["status"] == ("computed" if drained else "drafted")


# ---- the drain Lambda ------------------------------------------------------------------------------

def test_the_drain_lambda_passes_the_reason_to_every_item(monkeypatch):
    import lambdas.agent_switch.handler as h
    monkeypatch.setattr(h.agent_switch_aws, "agents_drained", lambda: True)
    monkeypatch.setattr(h.agent_switch_aws, "drain_reason", lambda: "game day")
    assert h.handler({"action": "switch"}) == {"drained": True, "reason": "game day"}
    monkeypatch.setattr(h.agent_switch_repo, "held_by_agents", lambda db: [{"exceptionId": 3}, {"exceptionId": 9}])
    assert h.handler({"action": "find", "reason": "game day"}, db=object()) == \
        {"items": [{"exceptionId": 3, "reason": "game day"}, {"exceptionId": 9, "reason": "game day"}]}
    monkeypatch.setattr(h.agent_switch_repo, "hand_to_owner", lambda db, i, r: {"exceptionId": i, "reason": r})
    assert h.handler({"action": "handoff", "exceptionId": "3", "reason": ""}, db=object()) == \
        {"exceptionId": 3, "reason": "drain mode is on"}
    monkeypatch.setattr(h.agent_switch_repo, "still_unowned", lambda db, ids: [i for i in ids if i > 5])
    assert h.handler({"action": "verify", "held": [{"exceptionId": 3}, {"exceptionId": 9}]}, db=object()) == \
        {"unowned": [9], "allOwned": False}
    with pytest.raises(ValueError):
        h.handler({"action": "restart"}, db=object())


# ---- the game day, dry run ------------------------------------------------------------------------

BASE = ["--dry-run", "--stopped-by", "ana:ops", "--reason", "calm-day game day", "--restart-by", "sam:controller",
        "--approved-by", "lee:ap_clerk", "--check", "cause_known", "--check", "evals_pass"]
ENFORCED = ["--mode", "triage=ENFORCE", "--mode", "supplier_comms=ENFORCE", "--mode", "document_reviewer=ENFORCE"]


def run_gameday(argv):
    lines = []
    code = gameday_stop.main(argv, out=lines.append)
    return code, "\n".join(lines)


def test_the_game_day_passes_when_every_gateway_enforces(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)              # importing boto3 would fail: no AWS here
    code, text = run_gameday(BASE + ENFORCED)
    assert code == 0, text
    assert text.count("tools denied by the policies it holds") == 3
    assert f"{len(taxonomy.TYPES)} exceptions handed to owners, none left with an agent" in text
    assert "an exception raised during the stop went to ops" in text
    assert text.count("decides exactly as before the stop") == 3
    assert text.endswith("PASSED")


def test_the_first_game_day_on_the_default_deploy_finds_the_log_only_engine():
    code, text = run_gameday(BASE)
    assert code == 1
    assert "FAIL triage: its engine is in LOG_ONLY; the Deny is logged and the call goes through" in text
    assert "supplier_comms: no policy engine, so Cedar can't stop it; only drain does" in text
    assert "restart refused, agents stay stopped:" in text
    assert f"not yet: {switch.RESTART_CHECKS['gateways_enforce']}" in text


def test_the_game_day_refuses_a_one_person_restart_and_leaves_the_agents_stopped():
    world = gameday_stop.FakeWorld({k: "ENFORCE" for k in gameday_stop.DEFAULT_MODES})
    args = gameday_stop.parse(BASE[:-6] + ["--restart-by", "sam:controller", "--approved-by", "sam:controller",
                                           "--check", "cause_known", "--check", "evals_pass"])
    lines = []
    assert gameday_stop.run(world, args, lines.append) == 1
    assert "a restart takes two different people" in "\n".join(lines)
    assert all(gameday_stop.fleet.stop_policy_name(k) in world.policy_names(k) for k in gameday_stop.DEFAULT_MODES)
    assert world.read_drain() == (True, "calm-day game day")
    assert not [c for c in world.calls if c.startswith("DeletePolicy")]


def test_the_stop_half_alone_and_a_stop_without_a_reason():
    code, text = run_gameday(["--dry-run", "--phase", "stop", "--stopped-by", "ana:ops", "--reason", "3 a.m."] + ENFORCED)
    assert code == 0 and "restart" not in text
    assert run_gameday(["--dry-run", "--stopped-by", "ana:ops", "--reason", " "])[0] == 2
    assert run_gameday(["--dry-run", "--stopped-by", "svc", "--reason", "x"])[0] == 2


def test_the_game_day_runs_its_calls_in_order():
    world = gameday_stop.FakeWorld({k: "ENFORCE" for k in gameday_stop.DEFAULT_MODES})
    assert gameday_stop.run(world, gameday_stop.parse(BASE), lambda _: None) == 0
    creates = [c for c in world.calls if c.startswith("CreatePolicy")]
    deletes = [c for c in world.calls if c.startswith("DeletePolicy")]
    assert creates == [f"CreatePolicy stop_{k}" for k in gameday_stop.DEFAULT_MODES]
    assert deletes == [f"DeletePolicy stop_{k}" for k in gameday_stop.DEFAULT_MODES]
    assert world.calls.index(creates[-1]) < world.calls.index("StartDeployment drain=on") < \
        world.calls.index(deletes[0]) < world.calls.index("StartDeployment drain=off")
