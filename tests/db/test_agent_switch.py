"""Day 29 on a real Postgres: drain finds what agents hold, hands each to its owner through the
lifecycle with the agent's evidence, repeats safely, and leaves a person's work alone."""
import json
from datetime import datetime, timezone

import pytest

from db import agent_switch_repo, exceptions_repo, triage_repo
from truemargin.agent_switch import handoff
from truemargin.exceptions import lifecycle, taxonomy

pytest.importorskip("psycopg")

NOW = datetime(2026, 12, 17, 15, tzinfo=timezone.utc)
TRIAGE = triage_repo.AGENT
COMMS = lifecycle.Actor("agent:supplier-comms", "agent")
ANA = lifecycle.Actor("s-ana", "person", ("ap_clerk",))
REASON = "game day: the agents are stopped on purpose"


def raise_(db, type_code: str, n: int) -> int:
    i, _ = exceptions_repo.raise_exception(db, key=f"gameday-{type_code}-{n}", type=type_code, title=type_code,
                                           evidence={"document_id": n}, now=NOW)
    return i


@pytest.fixture()
def inbox(db):
    """One exception of every type. Agents have the last word on most; a person on one; one waits for an
    approver; one was proposed by triage with a decision record behind it."""
    ids = {t.code: raise_(db, t.code, n) for n, t in enumerate(taxonomy.TYPES, start=1)}
    for code, i in ids.items():
        if code in ("match.price", "packing_list_errors"):
            continue
        agent = COMMS if code == "milestone_overdue" else TRIAGE
        exceptions_repo.act(db, i, lifecycle.Event("comment", note="the agent's view", details={"toolCalls": 2}),
                            agent, NOW)
    mp = ids["match.price"]                         # proposed, then sent to an approver by day 24's workflow
    exceptions_repo.act(db, mp, lifecycle.Event("propose", note="Proposed accepted_variance",
                                                resolution="accepted_variance"), TRIAGE, NOW)
    exceptions_repo.act(db, mp, lifecycle.Event("send_for_approval", note="waiting for an approver"),
                        lifecycle.Actor("system:approvals", "system"), NOW)
    exceptions_repo.act(db, ids["packing_list_errors"],
                        lifecycle.Event("comment", note="I am on it", details={}), ANA, NOW)
    sq = ids["match.quantity_short"]
    rec = triage_repo.append(db, sq, "proposal", TRIAGE, {"resolution": "debit_note"},
                             ["variance:3", "receipt:1"], NOW)
    exceptions_repo.act(db, sq, lifecycle.Event("propose", note="Proposed debit_note", resolution="debit_note",
                                                details={"decisionRecordId": rec["id"]}), TRIAGE, NOW)
    return ids


def test_drain_finds_exactly_what_agents_hold(db, inbox):
    held = agent_switch_repo.held_by_agents(db)
    assert {h["exceptionId"] for h in held} == set(inbox.values()) - {inbox["match.price"],
                                                                      inbox["packing_list_errors"]}
    assert {h["ownerRole"] for h in held} <= set(taxonomy.ROLES)
    assert next(h for h in held if h["exceptionId"] == inbox["match.quantity_short"])["status"] == "proposed"


def test_every_held_exception_goes_to_its_owner_with_the_agents_evidence_and_nothing_is_left(db, inbox):
    held = agent_switch_repo.held_by_agents(db)
    outs = [agent_switch_repo.hand_to_owner(db, h["exceptionId"], REASON, NOW) for h in held]
    assert all(o["changed"] and o["owner"] in taxonomy.ROLES for o in outs)
    assert agent_switch_repo.held_by_agents(db) == []
    assert agent_switch_repo.still_unowned(db, [o["exceptionId"] for o in outs]) == []

    sq = inbox["match.quantity_short"]
    row = exceptions_repo.get(db, sq)
    assert (row["status"], row["owner_role"]) == ("open", "ap_clerk")      # withdrawn back to the owner's queue
    evs = exceptions_repo.events(db, sq)
    assert [(e["actor"], e["action"]) for e in evs[-2:]] == [(handoff.ACTOR.id, "withdraw"), (handoff.ACTOR.id, "comment")]
    det = evs[-1]["details"]
    assert det["owner"] == "ap_clerk" and det["agent"] == "agent:triage" and det["drain"] is True
    assert det["evidence"] == ["document_id:" + str(list(taxonomy.BY_CODE).index("match.quantity_short") + 1),
                               "variance:3", "receipt:1"]
    assert REASON in evs[-1]["note"]
    # the decision record stays: what the agent proposed is evidence now, not a decision
    assert [r["kind"] for r in triage_repo.records(db, sq)] == ["proposal"]
    assert triage_repo.verify_chain(db)["intact"]
    assert sq in {v["id"] for v in exceptions_repo.list_inbox(db, roles=("ap_clerk",), now=NOW)}


def test_handing_over_twice_changes_nothing_the_second_time(db, inbox):
    i = inbox["milestone_overdue"]
    first = agent_switch_repo.hand_to_owner(db, i, REASON, NOW)
    n = len(exceptions_repo.events(db, i))
    second = agent_switch_repo.hand_to_owner(db, i, REASON, NOW)
    assert first["changed"] and not second["changed"] and second["owner"] == first["owner"] == "ops"
    assert len(exceptions_repo.events(db, i)) == n


def test_a_persons_work_and_a_waiting_approval_are_left_alone(db, inbox):
    for code in ("packing_list_errors", "match.price"):
        before = exceptions_repo.events(db, inbox[code])
        out = agent_switch_repo.hand_to_owner(db, inbox[code], REASON, NOW)
        assert not out["changed"] and exceptions_repo.events(db, inbox[code]) == before


def test_verify_names_an_exception_still_with_an_agent_or_missing(db, inbox):
    i = inbox["vendor_bank_change"]
    assert agent_switch_repo.still_unowned(db, [i, 999_999]) == [i, 999_999]
    agent_switch_repo.hand_to_owner(db, i, REASON, NOW)
    assert agent_switch_repo.still_unowned(db, [i]) == []
    assert agent_switch_repo.still_unowned(db, []) == []


def test_a_worker_that_finds_drain_on_says_so_on_the_exception(db, inbox, monkeypatch):
    import lambdas.triage_api.handler as h
    monkeypatch.setattr(h, "_db", db)
    monkeypatch.setattr(h.agent_switch_aws, "agents_drained", lambda: True)
    monkeypatch.setattr(h, "invoke_agent", lambda *a: pytest.fail("the agent was asked while drained"))
    i = inbox["receiving_damaged"]
    assert h.worker({"exceptionId": i, "token": "tok", "askedBy": "user:ana@example.com"})["drained"] is True
    last = exceptions_repo.events(db, i)[-1]
    assert (last["actor"], last["actor_kind"], last["action"]) == ("system:agent-switch", "system", "comment")
    assert last["details"] == {"drain": True, "agent": "agent:triage", "askedBy": "user:ana@example.com"}
    assert exceptions_repo.get(db, i)["status"] == "open"
    assert agent_switch_repo.held_by_agents(db) and i not in {x["exceptionId"] for x in agent_switch_repo.held_by_agents(db)}
    assert json.dumps(last["details"])                                     # stored as jsonb, read back whole
