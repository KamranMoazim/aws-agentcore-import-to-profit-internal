"""Day 21: who may do what to an exception, and what the inbox shows."""
from datetime import datetime, timezone

import pytest

from truemargin.exceptions import aging, lifecycle
from truemargin.exceptions.lifecycle import Actor, Event, Refused

UTC = timezone.utc
RAISED = datetime(2026, 10, 7, 14, 0, tzinfo=UTC)        # Wednesday 10:00 New York

BUYER = Actor("user:mei", "person", ("buyer",))
OPS = Actor("user:dan", "person", ("ops",))
CLERK = Actor("user:ana", "person", ("ap_clerk",))
CONTROLLER = Actor("user:ruth", "person", ("controller",))
AGENT = Actor("agent:triage", "agent")
SYSTEM = Actor("system:approvals", "system")


def row(type_="invoice_vs_packing_list", owner="buyer", status="open", **kw):
    r = {"id": 1, "exception_key": "k", "type": type_, "status": status, "owner_role": owner, "title": "t",
         "raised_at": RAISED, "due_at": aging.due_at(RAISED, 8), "waiting_since": None, "resolved_at": None,
         "resolution": None, "amount_minor": 11000, "currency": "USD"}
    r.update(kw)
    return r


DEBIT = Event("resolve", note="claimed", resolution="debit_note",
              details={"debit_note_ref": "DN-1042-01", "amount_minor": 11000, "currency": "USD"})


def test_the_owner_resolves_with_an_allowed_resolution_and_its_fields():
    lifecycle.check(row(), DEBIT, BUYER)
    out = lifecycle.apply(row(), DEBIT, BUYER, RAISED)
    assert out["status"] == "resolved" and out["resolution"] == "debit_note" and out["resolved_by"] == "user:mei"


def test_someone_else_s_exception_is_refused():
    with pytest.raises(Refused, match="belongs to buyer") as e:
        lifecycle.check(row(), DEBIT, OPS)
    assert e.value.kind == "forbidden"


def test_the_controller_may_act_on_anything():
    lifecycle.check(row(), DEBIT, CONTROLLER)


@pytest.mark.parametrize("action", ["resolve", "dismiss", "approve", "reject", "reassign", "reopen", "wait"])
def test_an_agent_can_propose_and_nothing_else(action):
    with pytest.raises(Refused) as e:
        lifecycle.check(row(status="resolved" if action == "reopen" else
                            "awaiting_approval" if action in ("approve", "reject") else "open"),
                        Event(action, note="x", resolution="debit_note"), AGENT)
    assert e.value.kind == "forbidden"
    lifecycle.check(row(), Event("propose"), AGENT)


def test_people_cannot_approve_through_the_inbox():
    with pytest.raises(Refused, match="approval workflow"):
        lifecycle.check(row(status="awaiting_approval"), Event("approve"), CONTROLLER)
    lifecycle.check(row(status="awaiting_approval"), Event("approve", resolution="debit_note"), SYSTEM)


def test_a_resolution_the_type_does_not_allow_is_refused():
    with pytest.raises(Refused, match="cannot be closed as no_action_needed"):
        lifecycle.check(row(), Event("dismiss", note="meh", resolution="no_action_needed"), BUYER)


def test_a_resolution_without_its_evidence_is_refused():
    with pytest.raises(Refused, match="debit_note needs debit_note_ref"):
        lifecycle.check(row(), Event("resolve", note="x", resolution="debit_note",
                                     details={"amount_minor": 11000, "currency": "USD"}), BUYER)


def test_closing_needs_a_note():
    with pytest.raises(Refused, match="needs a note"):
        lifecycle.check(row(), Event("resolve", resolution="debit_note", details=DEBIT.details), BUYER)


def test_dismissals_and_resolutions_are_not_interchangeable():
    with pytest.raises(Refused, match="not a dismissal"):
        lifecycle.check(row(), Event("dismiss", note="x", resolution="debit_note", details=DEBIT.details), BUYER)


def test_a_bank_change_closes_only_after_a_call_back_on_the_number_on_file():
    bank = row("vendor_bank_change", "controller", amount_minor=968800)
    call = {"called_number_source": "email_signature", "confirmed_by": "Mr Liang, finance", "call_time": "x"}
    with pytest.raises(Refused, match="number in the vendor master"):
        lifecycle.check(bank, Event("resolve", note="called", resolution="verified_by_callback", details=call),
                        CONTROLLER)
    call["called_number_source"] = "vendor_master"
    lifecycle.check(bank, Event("resolve", note="called", resolution="verified_by_callback", details=call),
                    CONTROLLER)
    with pytest.raises(Refused, match="belongs to controller"):
        lifecycle.check(bank, Event("resolve", note="called", resolution="verified_by_callback", details=call), CLERK)


def test_only_the_controller_reassigns_and_reopens():
    with pytest.raises(Refused, match="only the controller"):
        lifecycle.check(row(), Event("reassign", note="x", owner_role="ops"), BUYER)
    lifecycle.check(row(), Event("reassign", note="ops counts cartons", owner_role="ops"), CONTROLLER)
    with pytest.raises(Refused, match="only the controller"):
        lifecycle.check(row(status="resolved"), Event("reopen", note="x"), BUYER)


def test_closed_is_closed():
    with pytest.raises(Refused) as e:
        lifecycle.check(row(status="resolved"), DEBIT, BUYER)
    assert e.value.kind == "state"


def test_waiting_stops_the_sla_clock():
    wait_at = datetime(2026, 10, 7, 16, 0, tzinfo=UTC)        # 12:00, 2 business hours in
    resume_at = datetime(2026, 10, 9, 16, 0, tzinfo=UTC)      # Friday 12:00, 16 business hours later
    r = row()
    lifecycle.check(r, Event("wait", note="asked Lianyi for a carton count", waiting_on="supplier"), BUYER)
    r.update(lifecycle.apply(r, Event("wait", waiting_on="supplier"), BUYER, wait_at))
    assert r["status"] == "waiting"
    v = lifecycle.view(r, resume_at)
    assert not v["breached"] and v["slaLeftSeconds"] == 6 * 3600
    r.update(lifecycle.apply(r, Event("resume"), BUYER, resume_at))
    assert r["status"] == "open" and r["waiting_since"] is None
    assert aging.business_seconds(resume_at, r["due_at"]) == 6 * 3600


def test_the_view_shows_age_breach_and_who_it_escalates_to():
    v = lifecycle.view(row(), datetime(2026, 10, 9, 15, 0, tzinfo=UTC))
    assert (v["age"], v["bucket"], v["breached"], v["escalatedTo"]) == ("2d 1h", "1_to_3_days", True, "controller")
    assert v["slaLeftSeconds"] == -9 * 3600
    fresh = lifecycle.view(row(), datetime(2026, 10, 7, 15, 0, tzinfo=UTC))
    assert (fresh["breached"], fresh["escalatedTo"], fresh["slaLeftSeconds"]) == (False, None, 7 * 3600)


def test_the_inbox_puts_breached_then_severe_then_expensive_first():
    now = datetime(2026, 10, 9, 15, 0, tzinfo=UTC)
    late_small = lifecycle.view(row(id=1, amount_minor=100), now)
    fresh_big = lifecycle.view(row(id=2, amount_minor=900_000, raised_at=now, due_at=aging.due_at(now, 8)), now)
    late_big = lifecycle.view(row(id=3, amount_minor=11000), now)
    late_low = lifecycle.view(row("margin_moved", "controller", id=4, amount_minor=None,
                                  due_at=aging.due_at(RAISED, 1)), now)
    order = [v["id"] for v in sorted([fresh_big, late_low, late_small, late_big], key=lifecycle.inbox_order)]
    assert order == [3, 1, 4, 2]
