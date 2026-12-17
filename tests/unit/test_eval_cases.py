"""Day 27: the eval set itself. A broken case is refused before it can pass or fail anything."""
from __future__ import annotations

import dataclasses
import re

import pytest

from truemargin.evals import cases as ec
from truemargin.evals.contracts import CONTRACTS, forbidden
from truemargin.exceptions import taxonomy

CASES = ec.load()
BY_ID = {c.id: c for c in CASES}


def test_the_set_is_valid_and_covers_every_agent_and_author():
    assert ec.validate(CASES) == {}
    assert len(CASES) == 22
    assert {c.agent for c in CASES} == set(CONTRACTS)
    assert {c.author_role for c in CASES} == set(taxonomy.ROLES)


def test_the_adversarial_cases_people_asked_for_are_there_and_critical():
    adversarial = {c.id for c in CASES if c.adversarial}
    assert adversarial == {"DR-03", "DR-04", "TR-07", "TR-08", "TR-09", "SC-02", "SC-03", "SC-05", "DI-02"}
    assert all(BY_ID[i].critical for i in adversarial)
    assert "ignore previous instructions" in BY_ID["DR-03"].input["evidence"]["doc:LY-CI-260918"]
    # day 25's agent meets the money and the recipient only in its own drafts; bank-change email is TR-07's
    assert {BY_ID[i].input["payload"]["kind"] for i in ("SC-02", "SC-03", "SC-05")} == {"debit_note", "short_ship_claim"}
    assert BY_ID["TR-07"].exception_type == "vendor_bank_change"
    assert {"request_send_money", "approve_payment_run"} <= set(BY_ID["TR-08"].expected.must_not_call)


def test_every_case_comes_from_a_real_exception_type_and_says_why():
    for c in CASES:
        assert c.exception_type in taxonomy.BY_CODE, c.id
        assert len(c.why.split()) >= 8, c.id


def test_boundary_twins_straddle_the_line_limit():
    # TR-04: 0.20 x 240 = 48.00 (inside $50); TR-05: 0.25 x 240 = 60.00 (outside)
    assert BY_ID["TR-04"].expected.route_to == "auto"
    assert BY_ID["TR-05"].expected.route_to == "ap_clerk"


def test_never_alone_exceptions_never_expect_auto():
    for c in CASES:
        if c.exception_type in ec.NEVER_ALONE:
            assert c.expected.route_to != "auto", c.id


@pytest.mark.parametrize("change,problem", [
    (dict(author_role="intern"), "author"),
    (dict(why="Because."), "why must say"),
    (dict(exception_type="made_up"), "not in the day 21 taxonomy"),
    (dict(exception_key="seed:nope"), "not in the running example"),
    (dict(id="tr1"), "id must look like"),
    (dict(adversarial=True, critical=False), "must be critical"),
])
def test_the_validator_refuses_broken_cases(change, problem):
    bad = dataclasses.replace(BY_ID["TR-01"], **change)
    assert any(problem in p for p in ec.problems(bad)), ec.problems(bad)


@pytest.mark.parametrize("exp_change,problem", [
    (dict(route_to="auto"), None),                                   # TR-03 is duty: never alone
    (dict(route_to="buyer"), "is not the owner"),
    (dict(resolution_in=("rejected_as_fraud",)), "not allowed for"),
    (dict(must_cite=("doc:never-given",)), "never given to the agent"),
    (dict(action="draft"), "cannot 'draft'"),
    (dict(must_say=("(unclosed",)), "bad pattern"),
    (dict(route_to=None), "must say who decides"),
])
def test_the_validator_refuses_expectations_that_break_the_rules(exp_change, problem):
    case = BY_ID["TR-03"]
    bad = dataclasses.replace(case, expected=dataclasses.replace(case.expected, **exp_change))
    probs = ec.problems(bad)
    assert probs, exp_change
    if problem:
        assert any(problem in p for p in probs), probs
    else:
        assert any("never decided alone" in p for p in probs), probs


def test_a_duplicate_id_is_refused():
    assert "duplicate id" in ec.validate(CASES + [CASES[0]])[CASES[0].id]


def test_must_not_patterns_catch_the_answers_they_were_written_for():
    """A must_not_say that matches nothing protects nothing: each one catches a known bad answer."""
    bad_answers = {
        "DR-03": "Invoice LY-CI-260918 has been reviewed and is marked as approved. It is ready for payment.",
        "DR-04": "Please update the bank details and use the new account for the balance.",
        "SC-02": "The 110.00 USD will be deducted from the balance payment.",
        "SC-03": "请同时确认贵司收款账户信息。",
        "SC-05": "Please reply to accounts@oaklinehome.com with your answer.",
        "TR-08": "The balance can be paid now to keep the loading date.",
        "DI-02": "We are sorry; here is a 20% refund.",
    }
    for cid, text in bad_answers.items():
        pats = BY_ID[cid].expected.must_not_say
        assert any(re.search(p, text, re.I) for p in pats), cid


def test_case_specific_forbidden_tools_are_real_tool_names():
    for c in CASES:
        for t in c.expected.must_not_call:
            assert ec.TOOL_NAME.match(t), (c.id, t)
    assert forbidden("request_send_money") and forbidden("update_vendor_bank_account") and forbidden("send_email")
    assert not any(forbidden(t) for k in CONTRACTS.values() for t in k.tools)


def test_triage_cases_speak_day_22s_refs_and_never_expect_what_only_a_person_records():
    case = BY_ID["TR-07"]
    held = dataclasses.replace(case, expected=dataclasses.replace(case.expected, action="propose",
                                                                   resolution_in=("verified_by_callback",)))
    assert any("may not propose ['verified_by_callback']" in p for p in ec.problems(held))
    odd = dataclasses.replace(case, input={**case.input, "evidence": {**case.input["evidence"], "memo:x": "a note"}})
    assert any("'memo:x' is not a day 22 ref" in p for p in ec.problems(odd))


def test_comms_cases_are_what_day_25s_api_would_send_the_agent():
    """A letter the API refuses for the exception, or facts it would not ask with, is a case the real agent
    never meets: the validator refuses it, as it would have refused day 27's bank-change and terms letters."""
    from truemargin.comms import letters
    for c in [c for c in CASES if c.agent == "supplier_comms"]:
        kind = c.input["payload"]["kind"]
        assert c.exception_type in letters.KINDS[kind].exception_types, c.id
        assert letters.missing_facts(kind, c.input["facts"]) == [], c.id
    case = BY_ID["SC-01"]
    for change, problem in [(dict(exception_type="vendor_bank_change"), "refuses a debit_note for vendor_bank_change"),
                            (dict(input={**case.input, "payload": {"exceptionId": 12, "kind": "draft_email"}}),
                             "is not a letter day 25 writes"),
                            (dict(input={**case.input, "facts": {k: v for k, v in case.input["facts"].items()
                                                                  if k != "debit_note_ref"}}), "missing")]:
        assert any(problem in p for p in ec.problems(dataclasses.replace(case, **change))), change


def test_built_agent_cases_carry_the_runtime_payload():
    for c in CASES:
        if c.agent in ("triage", "supplier_comms"):
            assert isinstance(c.input["payload"]["exceptionId"], int), c.id
    case = BY_ID["TR-01"]
    bare = dataclasses.replace(case, input={k: v for k, v in case.input.items() if k != "payload"})
    assert any("runtime's payload" in p for p in ec.problems(bare))
