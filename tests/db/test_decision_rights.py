"""Day 23 on a real Postgres: the system settles a small variance alone only inside the decision
rights, re-reading the numbers instead of trusting the agent's, and never past the fleet's daily cap."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from db import exceptions_repo, triage_repo
from db.executor import DatabaseError
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_matching import billed, pass1  # noqa: F401  (fixtures)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from tests.db.test_triage import raised, short_id  # noqa: F401  (fixture)
from truemargin.exceptions import lifecycle

pytest.importorskip("psycopg")

WHY = "The bill is a few percent over the accrual and the extra line is the usual CFS charge."
# 15:00 in New York on a weekday; the fleet cap counts from midnight New York time
NOW = datetime(2026, 11, 4, 20, 0, tzinfo=timezone.utc)


def freight(db, key: str, billed_minor: int, accrued_minor: int = 318_000, now=NOW) -> int:
    ex_id, _ = exceptions_repo.raise_exception(
        db, key=f"test:freight:{key}", type="freight_vs_accrual", title=f"freight {key}",
        amount_minor=abs(billed_minor - accrued_minor), currency="USD",
        evidence={"billedUsdMinor": billed_minor, "accruedUsdMinor": accrued_minor}, now=now - timedelta(hours=2))
    return ex_id


def settle(db, ex_id, kind="freight_vs_accrual", bp=None, usd=None, now=NOW, evidence=None):
    row = exceptions_repo.get(db, ex_id)
    if bp is None:
        f = triage_repo.facts(db, row)
        bp, usd = f["varianceBp"], f["amountUsdMinor"]
    return triage_repo.resolve_within_tolerance(db, ex_id, kind, bp, usd, WHY,
                                                evidence or [f"exception:{ex_id}"], now=now)


def test_a_small_freight_difference_is_settled_alone_and_recorded_for_the_decision_rights(raised):
    ex_id = freight(raised, "small", 327_540)                      # 3%, 95.40 USD
    out = settle(raised, ex_id)
    assert (out["policyId"], out["amountUsdMinor"], out["settledToday"]) == (
        "resolve_freight_within_tolerance", 9540, 9540)
    row = exceptions_repo.get(raised, ex_id)
    assert (row["status"], row["resolution"], row["resolved_by"]) == (
        "resolved", "accepted_variance", "system:decision-rights")
    [rec] = triage_repo.records(raised, ex_id)
    assert (rec["kind"], rec["actor"], rec["actor_kind"]) == ("auto_resolution", "system:decision-rights", "system")
    assert rec["body"]["requestedBy"] == "agent:triage"
    assert (rec["body"]["varianceBp"], rec["body"]["policyId"]) == (300, "resolve_freight_within_tolerance")
    assert rec["evidence"] == [f"exception:{ex_id}"]
    assert triage_repo.verify_chain(raised)["intact"]
    last = exceptions_repo.events(raised, ex_id)[-1]
    assert (last["action"], last["actor"]) == ("auto_resolve", "system:decision-rights")


def test_the_lamps_are_outside_the_limits_and_stay_with_a_person(raised):
    ex_id = short_id(raised)
    f = triage_repo.facts(raised, exceptions_repo.get(raised, ex_id))
    assert (f["varianceBp"], f["amountUsdMinor"]) == (500, 11000)
    with pytest.raises(triage_repo.Refused, match="5.00% is not under 2.00%"):
        settle(raised, ex_id, "match.quantity_short", 500, 11000, evidence=["variance:1"])
    assert exceptions_repo.get(raised, ex_id)["status"] == "open"
    assert triage_repo.records(raised, ex_id) == []


def test_bluewaters_bill_is_under_300_usd_but_not_under_5_percent(raised):
    ex_id = freight(raised, "bluewater", 341_200, 318_000)         # BWF-88213: 7.3%, 232.00 USD
    with pytest.raises(triage_repo.Refused, match="7.30% is not under 5.00%"):
        settle(raised, ex_id)


def test_numbers_that_dont_match_the_records_are_refused(raised):
    ex_id = freight(raised, "claimed", 341_200)
    # the agent claims 4.9% to slip under the freight limit: Cedar would allow the call, the tool won't
    with pytest.raises(triage_repo.Refused, match="the records say 730 bp and 23200"):
        settle(raised, ex_id, bp=490, usd=23_200)
    with pytest.raises(triage_repo.Refused, match="is freight_vs_accrual, not match.price"):
        settle(raised, ex_id, kind="match.price", bp=730, usd=23_200)
    assert exceptions_repo.get(raised, ex_id)["status"] == "open"


@pytest.mark.parametrize("kind", ["duty_vs_estimate", "vendor_bank_change"])
def test_never_alone_types_are_refused_whatever_the_numbers(raised, kind):
    ex_id, _ = exceptions_repo.raise_exception(raised, key=f"test:{kind}", type=kind, title=kind,
                                               amount_minor=1, currency="USD", now=NOW)
    with pytest.raises(triage_repo.Refused, match="compliance|call-back"):
        settle(raised, ex_id, kind, 1, 1)


def test_a_freight_exception_without_the_numbers_on_record_goes_to_a_person(raised):
    ex_id, _ = exceptions_repo.raise_exception(raised, key="test:freight:bare", type="freight_vs_accrual",
                                               title="no numbers", amount_minor=100, currency="USD", now=NOW)
    with pytest.raises(triage_repo.Refused, match="not on record in USD"):
        settle(raised, ex_id, bp=10, usd=100)


def test_the_fleet_cap_stops_the_fourth_settlement_of_the_day_and_resets_at_midnight_new_york(raised):
    ids = [freight(raised, f"cap{i}", 700_000 + 29_999, 700_000) for i in range(4)]    # 4.29%, 299.99 USD each
    for ex_id in ids[:3]:
        settle(raised, ex_id)
    assert triage_repo.settled_today(raised, NOW) == 89_997
    with pytest.raises(triage_repo.Refused, match="899.97 USD was already settled .* 1,000.00 USD cap"):
        settle(raised, ids[3])
    assert exceptions_repo.get(raised, ids[3])["status"] == "open"
    # 23:59 in New York is still the same day; 00:01 the next day starts again
    late = datetime(2026, 11, 5, 4, 59, tzinfo=timezone.utc)
    assert triage_repo.settled_today(raised, late) == 89_997
    next_day = datetime(2026, 11, 5, 5, 1, tzinfo=timezone.utc)
    assert triage_repo.settled_today(raised, next_day) == 0
    settle(raised, ids[3], now=next_day)
    assert exceptions_repo.get(raised, ids[3])["status"] == "resolved"


def test_evidence_must_name_real_records(raised):
    ex_id = freight(raised, "ev", 327_540)
    with pytest.raises(triage_repo.Refused, match="not a record the read tools returned"):
        settle(raised, ex_id, evidence=["exception:999999"])


def test_nobody_else_can_use_the_auto_resolve_action(raised):
    ex_id = freight(raised, "who", 327_540)
    ev = lifecycle.Event("auto_resolve", note="inside", resolution="accepted_variance",
                         details={"amount_minor": 9540, "currency": "USD"})
    for actor in (triage_repo.AGENT, lifecycle.Actor("s-ctrl", "person", ("controller",)),
                  lifecycle.Actor("system:approvals", "system"),
                  lifecycle.Actor("system:decision-rights", "person", ("controller",))):
        with pytest.raises(lifecycle.Refused, match="only the decision-rights check"):
            exceptions_repo.act(raised, ex_id, ev, actor, NOW)
    # and the decision-rights actor can't do anything else
    with pytest.raises(lifecycle.Refused, match="only the decision-rights check"):
        exceptions_repo.act(raised, ex_id, lifecycle.Event("dismiss", note="x", resolution="duplicate"),
                            triage_repo.DECISION_RIGHTS, NOW)


def test_an_auto_resolution_record_must_cite_evidence_and_name_the_decision_rights(raised):
    ex_id = freight(raised, "raw", 327_540)
    with pytest.raises(DatabaseError):
        raised.execute("""INSERT INTO ops.decision_record (exception_id, kind, actor, actor_kind, body, evidence,
                              prev_hash, hash, created_at)
                          VALUES (:e, 'auto_resolution', 'agent:triage', 'agent', '{"amountUsdMinor": 1}', '{}',
                                  repeat('a', 64), repeat('b', 64), now())""", {"e": ex_id})


def ctx(name):
    return SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": name}))


def test_the_resolve_lambda_settles_or_says_why_not_and_serves_nothing_else(raised, monkeypatch):
    import lambdas.triage_resolve.handler as h
    monkeypatch.setattr(h, "_db", raised)
    tool = ctx("triage-resolve___resolve_within_tolerance")
    big = freight(raised, "lambda-big", 341_200)
    out = h.handler({"exception_id": big, "exception_type": "freight_vs_accrual", "variance_bp": 730,
                     "amount_usd_minor": 23200, "reasoning": WHY, "evidence": [f"exception:{big}"]}, tool)
    assert out["resolved"] is False and "not under 5.00%" in out["refused"] and "propose" in out["next"]
    small = freight(raised, "lambda-small", 327_540)
    out = h.handler({"exception_id": small, "exception_type": "freight_vs_accrual", "variance_bp": 300,
                     "amount_usd_minor": 9540, "reasoning": WHY, "evidence": [f"exception:{small}"]}, tool)
    assert (out["resolved"], out["status"], out["policyId"]) == (True, "resolved", "resolve_freight_within_tolerance")
    assert h.handler({"exception_id": small}, ctx("triage-propose___propose_resolution"))["error"] == \
        "propose_resolution is not served here"
    assert "needs" in h.handler({"exception_id": small}, tool)["error"]
