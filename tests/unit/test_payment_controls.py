"""Dual control, who counts as an agent, what cancel means, checking the bank's record, wires."""
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.support import payments_example as px
from tests.support.mercury_fake import fixture
from truemargin.money import Money
from truemargin.payments import controls, instructions, runs

PEOPLE = px.people()
KEYSTONE = "4b9e1c22-8f0d-4a6b-b1e3-5c7d9e0f1a2b"


@pytest.mark.parametrize("arn,name", [
    ("arn:aws:sts::111122223333:assumed-role/oakline-ap-clerk/ap-clerk-session", "oakline-ap-clerk"),
    ("arn:aws:iam::111122223333:user/finance/controller", "controller"),
    ("arn:aws:iam::111122223333:role/oakline-controller", "oakline-controller"),
    ("plain-name", "plain-name"),
])
def test_role_name_drops_the_session(arn, name):
    assert controls.role_name(arn) == name


@pytest.mark.parametrize("principal", [
    PEOPLE["triage_agent"],
    "arn:aws:sts::111122223333:assumed-role/AmazonBedrockAgentCoreRuntime-supplier-comms/s",
    "arn:aws:sts::111122223333:assumed-role/truemargin-ops-analyst-agent/s",
])
def test_agents_are_refused_even_if_iam_ever_let_them_in(principal):
    with pytest.raises(controls.NotAllowed, match="agent"):
        controls.require_person(principal)


def test_no_identity_is_refused():
    with pytest.raises(controls.NotAllowed):
        controls.require_person(None)


def test_preparer_cannot_approve_even_from_another_session():
    other_session = PEOPLE["ap_clerk"].replace("ap-clerk-session", "second-tab")
    with pytest.raises(controls.NotAllowed, match="prepared"):
        controls.check_approver(PEOPLE["ap_clerk"], other_session)
    controls.check_approver(PEOPLE["ap_clerk"], PEOPLE["ap_clerk_2"])


def test_enterer_cannot_verify_bank_details():
    with pytest.raises(controls.NotAllowed):
        controls.check_verifier(PEOPLE["ap_clerk"], PEOPLE["ap_clerk"])
    controls.check_verifier(PEOPLE["ap_clerk"], PEOPLE["controller"])


@pytest.mark.parametrize("status,action", [
    ("prepared", "cancel_here"), ("approved", "cancel_here"), ("instruction_ready", "cancel_here"),
    ("submitted", "reject_in_bank"), ("cancel_requested", "reject_in_bank"),
    ("released", "too_late"), ("held", "nothing"), ("rejected", "nothing"), ("cancelled", "nothing"),
])
def test_what_cancel_means_at_each_step(status, action):
    assert controls.cancel_action(status) == action


def test_released_is_final_and_every_state_is_known():
    assert controls.REQUEST_TRANSITIONS["released"] == set()
    for old, news in controls.REQUEST_TRANSITIONS.items():
        assert news <= set(controls.REQUEST_TRANSITIONS), old
    assert not controls.can_move(controls.REQUEST_TRANSITIONS, "held", "approved")
    assert not controls.can_move(controls.REQUEST_TRANSITIONS, "released", "cancelled")


@pytest.mark.parametrize("mercury,ours", [("pendingApproval", "submitted"), ("approved", "released"),
                                          ("rejected", "rejected"), ("cancelled", "cancelled")])
def test_mercury_statuses_map_to_ours(mercury, ours):
    assert controls.status_from_mercury(mercury) == ours


def test_unknown_bank_status_is_an_error_not_a_guess():
    with pytest.raises(ValueError):
        controls.status_from_mercury("completed")


def test_bank_amount_is_usd_and_exact():
    assert controls.to_mercury_amount(Money.of("510.00", "USD")) == Decimal("510.00")
    with pytest.raises(ValueError, match="USD only"):
        controls.to_mercury_amount(Money.of("31010.00", "CNY"))
    with pytest.raises(ValueError):
        controls.to_mercury_amount(Money(0, "USD"))
    with pytest.raises(TypeError):
        controls.from_mercury_amount(510.0)


@given(st.integers(min_value=1, max_value=10**12))
def test_amount_to_the_bank_and_back_is_the_same_money(cents):
    m = Money(cents, "USD")
    assert controls.from_mercury_amount(controls.to_mercury_amount(m)) == m


def test_reconcile_finds_nothing_when_the_bank_has_what_was_approved():
    resp = fixture("get_request.pending.json")
    assert controls.reconcile(Money.of("510.00", "USD"), KEYSTONE, "ach", resp) == []


def test_reconcile_catches_an_amount_the_bank_has_differently():
    resp = fixture("get_request.amount_changed.json")
    assert controls.reconcile(Money.of("510.00", "USD"), KEYSTONE, "ach", resp) == [
        "amount: approved 510.00 USD, bank has 5,100.00 USD"]


def test_recipient_still_points_where_the_callback_said():
    assert controls.recipient_matches("6614", "0017", fixture("recipient.keystone.json")) == []


def test_recipient_edited_in_the_bank_after_verification_is_caught():
    problems = controls.recipient_matches("6614", "0017", fixture("recipient.keystone.edited.json"))
    assert problems == ["account ends 9051 in the bank, 6614 in the verified file",
                        "routing number differs from the verified file"]


def test_deleted_recipient_is_caught():
    r = fixture("recipient.keystone.json")
    r["status"] = "deleted"
    assert controls.recipient_matches("6614", None, r) == ["recipient status is 'deleted'"]


def test_wire_instruction_has_what_a_person_needs_and_no_full_account_number():
    run = runs.build_run("PR-2026-09-04", date(2026, 9, 4), px.payables(), px.accounts())
    dgbw = next(i for i in run.items if i.item_key == "PO-1043/deposit")
    w = instructions.wire_instruction(dgbw, px.accounts()["DGBW"], "Dongguan Brightway Textiles Co., Ltd.")
    assert (w["amount"], w["currency"], w["swift"], w["account_ending"], w["charges"]) == (
        "13290.00", "CNY", "SLKBCNDGXXX", "2093", "OUR")
    assert all(len(line) <= 35 for line in w["remittance"]) and len(w["remittance"]) <= 4
    assert "4400 1857 3300 2093" not in str(w) and "440018573300" not in str(w)


def test_wire_instruction_refuses_other_bank_details_than_approved():
    run = runs.build_run("PR-2026-09-04", date(2026, 9, 4), px.payables(), px.accounts())
    fsly = next(i for i in run.items if i.item_key == "PO-1042/deposit")
    acct = px.accounts()["FSLY"]
    newer = acct.__class__(**{**acct.__dict__, "version": 2})
    with pytest.raises(ValueError, match="version 1"):
        instructions.wire_instruction(fsly, newer, "Foshan Lianyi Furniture Co., Ltd.")


def test_remittance_that_does_not_fit_four_lines_is_refused():
    with pytest.raises(ValueError, match="4 of 35"):
        instructions.remittance_lines("x" * 30 + " " + "y " * 70)
