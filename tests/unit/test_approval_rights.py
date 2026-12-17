"""Day 24: who decides a proposal, what an approver may change, and the AWS calls around it."""
import json

import pytest

from db import approvals_aws
from truemargin.approvals import rights
from truemargin.approvals.rights import Refused

PROPOSAL = {"resolution": "debit_note", "details": {"amount_minor": 11000, "currency": "USD", "debit_note_ref": None},
            "leftForApprover": ["debit_note_ref"]}


@pytest.mark.parametrize("type_, usd, not_usd, role", [
    ("match.quantity_short", 11000, False, "ap_clerk"),
    ("match.quantity_short", 249_999, False, "ap_clerk"),
    ("match.quantity_short", 250_000, False, "controller"),
    ("match.quantity_short", None, True, "controller"),
    ("match.quantity_short", None, False, "ap_clerk"),
    ("duty_mismatch", 0, False, "ops"),
    ("vendor_bank_change", 0, False, "controller"),
    ("duty_vs_estimate", 10, False, "controller"),
])
def test_the_owner_decides_unless_the_controller_has_to(type_, usd, not_usd, role):
    r = rights.required_role(type_, usd, not_usd)
    assert r.role == role
    assert r.reason


def test_the_reason_says_why_in_dollars():
    assert "2,500.00 USD" in rights.required_role("match.quantity_short", 300_000).reason
    assert "110.00 USD at risk" in rights.required_role("match.quantity_short", 11000).reason


def decide_ok(**kw):
    args = dict(actor_id="user:ana@example.com", actor_kind="person", roles=("ap_clerk",), required="ap_clerk",
                requested_by="agent:triage")
    args.update(kw)
    rights.may_decide(**args)


def test_a_person_with_the_role_decides():
    decide_ok()
    decide_ok(roles=("controller",))                     # the controller can decide anything waiting
    decide_ok(roles=("buyer", "ap_clerk"))


@pytest.mark.parametrize("kw, why", [
    ({"actor_kind": "agent", "actor_id": "agent:triage"}, "only a person"),
    ({"actor_kind": "system", "actor_id": "system:approvals"}, "only a person"),
    ({"actor_id": "agent:user:x"}, "only a person"),
    ({"roles": ("buyer",)}, "waits on the ap clerk"),
    ({"roles": ("ops",), "required": "controller"}, "waits on the controller"),
    ({"requested_by": "user:ana@example.com", "roles": ("controller",)}, "someone else decides"),
])
def test_everyone_else_is_refused(kw, why):
    with pytest.raises(Refused, match=why) as e:
        decide_ok(**kw)
    assert e.value.kind == "forbidden"


def test_approve_takes_the_proposal_and_fills_in_only_what_was_left_for_a_person():
    o = rights.outcome(decision="approve", exception_type="match.quantity_short", proposal=PROPOSAL,
                       fills={"debit_note_ref": "DN-0007"})
    assert (o.resolution, o.details["debit_note_ref"], o.details["amount_minor"], o.changed) == (
        "debit_note", "DN-0007", 11000, ())
    with pytest.raises(Refused, match="debit_note needs debit_note_ref"):
        rights.outcome(decision="approve", exception_type="match.quantity_short", proposal=PROPOSAL)
    with pytest.raises(Refused, match="changing amount_minor is an edit"):
        rights.outcome(decision="approve", exception_type="match.quantity_short", proposal=PROPOSAL,
                       fills={"debit_note_ref": "DN-1", "amount_minor": 9000})


def test_an_edit_records_what_changed_and_needs_a_reason():
    o = rights.outcome(decision="edit", exception_type="match.quantity_short", proposal=PROPOSAL,
                       resolution="debit_note", details={"amount_minor": 9900, "currency": "USD"},
                       fills={"debit_note_ref": "DN-8"}, note="Supplier agreed to 99.00 on the call")
    assert o.changed == ("details.amount_minor",)
    o = rights.outcome(decision="edit", exception_type="match.quantity_short", proposal=PROPOSAL,
                       resolution="accepted_variance", details={"amount_minor": 11000, "currency": "USD"},
                       note="Lamps are cheap to replace; keep the supplier happy")
    assert o.changed == ("resolution",)          # dropping a blank field is no change
    with pytest.raises(Refused, match="needs a note"):
        rights.outcome(decision="edit", exception_type="match.quantity_short", proposal=PROPOSAL,
                       resolution="accepted_variance", details={"amount_minor": 11000, "currency": "USD"})
    with pytest.raises(Refused, match="nothing changed"):
        rights.outcome(decision="edit", exception_type="match.quantity_short", proposal=PROPOSAL,
                       resolution="debit_note", details={"amount_minor": 11000, "currency": "USD"},
                       fills={"debit_note_ref": "DN-8"}, note="the same thing as proposed")


@pytest.mark.parametrize("resolution, details, why", [
    ("cleared_by_rematch", {}, "cannot be closed as cleared_by_rematch"),
    ("written_off", {}, "cannot be closed as written_off"),
    ("accepted_variance", {"amount_minor": 11000}, "needs currency"),
    ("accepted_variance", {"amount_minor": -1, "currency": "USD"}, "zero or more"),
    ("accepted_variance", {"amount_minor": 1.5, "currency": "USD"}, "whole number"),
    ("accepted_variance", {"amount_minor": True, "currency": "USD"}, "whole number"),
])
def test_an_edit_stays_inside_what_the_type_allows(resolution, details, why):
    with pytest.raises(Refused, match=why):
        rights.outcome(decision="edit", exception_type="match.quantity_short", proposal=PROPOSAL,
                       resolution=resolution, details=details, note="a long enough note")


def test_reject_and_escalate_need_a_note_and_record_no_outcome():
    for d in ("reject", "escalate"):
        with pytest.raises(Refused, match="needs a note"):
            rights.outcome(decision=d, exception_type="match.quantity_short", proposal=PROPOSAL, note="no")
        assert rights.outcome(decision=d, exception_type="match.quantity_short", proposal=PROPOSAL,
                              note="the count was redone; it is 100") is None
    with pytest.raises(Refused, match="decide one of"):
        rights.outcome(decision="pay", exception_type="match.quantity_short", proposal=PROPOSAL)


def test_changed_fields_ignores_filling_in_a_blank():
    assert rights.changed_fields({"resolution": "a", "details": {"x": None, "y": 1}},
                                 {"resolution": "a", "details": {"x": "DN", "y": 1}}, ("x",)) == ()
    assert rights.changed_fields({"resolution": "a", "details": {"x": "old"}},
                                 {"resolution": "a", "details": {"x": "new"}}, ("x",)) == ("details.x",)


def test_limits_and_escalation():
    rights.edit_within_limit(("ap_clerk",), 249_999)
    rights.edit_within_limit(("ap_clerk",), None)
    rights.edit_within_limit(("controller",), 10_000_000)
    with pytest.raises(Refused, match="escalate it") as e:
        rights.edit_within_limit(("ap_clerk",), 250_000)
    assert e.value.kind == "forbidden"
    rights.can_escalate("ap_clerk")
    with pytest.raises(Refused, match="no one above") as e:
        rights.can_escalate("controller")
    assert e.value.kind == "state"


def test_what_happens_says_what_approving_does_and_that_nothing_is_paid():
    s = rights.what_happens("debit_note", PROPOSAL["details"], "USD", "match.quantity_short")
    assert "debit note [debit note ref, filled in when you approve] for 110.00 USD" in s
    assert s.endswith(rights.NOT_PAYMENT)
    assert "Nothing is paid" in s
    s = rights.what_happens("accepted_variance", {"amount_minor": 23200, "currency": "USD"}, "USD",
                            "freight_vs_accrual")
    assert s.startswith("The 232.00 USD difference is accepted")
    assert "The exception closes as cleared by rematch." in rights.what_happens(
        "cleared_by_rematch", {}, None, "match.quantity_short")


class FakeSfn:
    class exceptions:
        class ExecutionAlreadyExists(Exception):
            pass

        class TaskTimedOut(Exception):
            pass

        class InvalidToken(Exception):
            pass

        class TaskDoesNotExist(Exception):
            pass

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def start_execution(self, **kw):
        self.calls.append(("start", kw))
        if self.fail:
            raise self.fail

    def send_task_success(self, **kw):
        self.calls.append(("send", kw))
        if self.fail:
            raise self.fail


def test_one_workflow_per_proposal_and_starting_twice_is_fine():
    sfn = FakeSfn()
    assert approvals_aws.start(sfn, "arn:m", 7, 31) == "approval-7-31"
    [(_, kw)] = sfn.calls
    assert kw["name"] == "approval-7-31"
    assert json.loads(kw["input"]) == {"exceptionId": 7, "proposalRecordId": 31, "executionName": "approval-7-31"}
    approvals_aws.start(FakeSfn(FakeSfn.exceptions.ExecutionAlreadyExists()), "arn:m", 7, 31)


def test_a_lost_token_is_not_an_error_the_database_keeps_the_decision():
    sfn = FakeSfn()
    assert approvals_aws.send(sfn, "tok", {"decision": "approve"}) is True
    assert json.loads(sfn.calls[0][1]["output"]) == {"decision": "approve"}
    assert approvals_aws.send(sfn, None, {}) is False
    for err in (FakeSfn.exceptions.TaskTimedOut, FakeSfn.exceptions.InvalidToken, FakeSfn.exceptions.TaskDoesNotExist):
        assert approvals_aws.send(FakeSfn(err()), "tok", {}) is False
    with pytest.raises(RuntimeError):
        approvals_aws.send(FakeSfn(RuntimeError("throttled")), "tok", {})


def test_links_are_short_and_only_for_the_inbox_documents():
    calls = []

    class S3:
        def generate_presigned_url(self, op, Params, ExpiresIn):
            calls.append((op, Params, ExpiresIn))
            return "https://signed"

    p = approvals_aws.presigner(S3(), "inbox-bucket")
    assert p("inbox-bucket", "documents/ab/abc.pdf") == "https://signed"
    assert calls == [("get_object", {"Bucket": "inbox-bucket", "Key": "documents/ab/abc.pdf"}, 300)]
    assert p("other-bucket", "documents/ab/abc.pdf") is None
    assert p("inbox-bucket", "raw/mail.eml") is None
