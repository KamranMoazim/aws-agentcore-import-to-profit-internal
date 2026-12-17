"""Day 20: the daily journal to QuickBooks Online, against Postgres, with the December of the
running example posted through the posting and sales Lambdas first."""
from datetime import date

import pytest

from db import ledger_repo, qbo_sync_repo as sync
from db.executor import DatabaseError
from integrations.quickbooks.client import Credentials, QuickBooks
from tests.db.test_sales import _rates, lams, the_whole_month  # noqa: F401  (fixtures)
from tests.support.qbo import MemoryStore, client, fake
from truemargin import books_sync
from truemargin.books_sync import Journal

pytest.importorskip("psycopg")

DEC28 = "TM-20261228-01"


@pytest.fixture()
def month(db, lams):
    the_whole_month(lams)
    return db


def rows(db):
    return {r["doc_number"]: r for r in sync.outbox(db)}


def journal(db, doc) -> Journal:
    p = db.execute("SELECT payload FROM integration.outbox WHERE doc_number = :d", {"d": doc})[0]["payload"]
    return Journal.from_payload(p if isinstance(p, dict) else __import__("json").loads(p))


def values(db, doc=DEC28):
    r = rows(db)[doc]
    return {"request_id": r["request_id"], "doc_number": doc}


def exceptions(db):
    return {r["exception_key"]: r for r in db.execute(
        "SELECT exception_key, title, amount_minor, owner_role, stage FROM ops.exception WHERE type = 'sync_unconfirmed'")}


def only_dec28(db):
    """Go live on Dec 28, so one journal is built: the freight bill and its true-up."""
    assert sync.start(db, date(2026, 12, 28), "test")
    built = sync.build(db, date(2026, 12, 28))
    assert built.written == [DEC28]


def outcomes(db, doc=DEC28):
    return [(a["call"], a["outcome"]) for a in sync.attempts(db, doc)]


# ---------------------------------------------------------------- build

def test_nothing_is_built_before_a_person_sets_go_live(month):
    assert sync.build(month, date(2026, 12, 30)).not_started
    assert sync.outbox(month) == []


def test_one_journal_per_day_from_go_live(month):
    assert sync.start(month, date(2026, 12, 1), "kamran")
    assert not sync.start(month, date(2026, 11, 1), "someone else")          # set once
    built = sync.build(month, date(2026, 12, 30))
    assert built.written == ["TM-20261202-01", "TM-20261206-01", "TM-20261209-01", "TM-20261214-01",
                             "TM-20261219-01", "TM-20261222-01", "TM-20261228-01", "TM-20261230-01"]
    assert built.before_start == [] and built.blocked == []
    claimed = {int(r["entry_id"]) for r in month.execute("SELECT entry_id FROM integration.synced_entry")}
    assert claimed == set(range(7, 16))                  # September to November stay with the old books
    assert sync.build(month, date(2026, 12, 30)).written == []               # running it again adds nothing


def test_the_dec28_journal_nets_the_bill_and_its_true_up(month):
    only_dec28(month)
    j = journal(month, DEC28)
    lines = [(ln.qbo_name, ln.posting_type, ln.amount_minor, ln.vendor_id) for ln in j.lines]
    assert lines == [("Accounts Payable (A/P)", "Credit", 448500, "58"),
                     ("Inventory Asset", "Debit", 28098, None),
                     ("Accrued Freight", "Debit", 420000, None),
                     ("Landed Cost Variance", "Debit", 402, None)]
    assert j.entry_ids == (13, 14) and j.total_minor == 448500
    r = rows(month)[DEC28]
    assert r["state"] == "pending" and len(r["request_id"]) <= 50


def test_only_days_up_to_through_are_built(month):
    sync.start(month, date(2026, 12, 1), "test")
    assert sync.build(month, date(2026, 12, 27)).written[-1] == "TM-20261222-01"
    assert sync.build(month, date(2026, 12, 30)).written == [DEC28, "TM-20261230-01"]


def test_an_unmapped_account_holds_its_day_back_until_it_is_mapped(month):
    month.execute("DELETE FROM integration.qbo_account_map WHERE account_code = '5010'")
    sync.start(month, date(2026, 12, 1), "test")
    built = sync.build(month, date(2026, 12, 30))
    assert built.blocked == ["2026-12-28"] and DEC28 not in built.written
    assert "TM-20261230-01" in built.written                                 # other days still go
    assert "qbo:unmapped:account:5010" in exceptions(month)
    month.execute("""INSERT INTO integration.qbo_account_map (account_code, qbo_account_id, qbo_name)
                     VALUES ('5010', 88, 'Landed Cost Variance')""")
    assert sync.build(month, date(2026, 12, 30)).written == [DEC28]


def test_a_late_entry_for_a_day_already_sent_becomes_its_second_journal(month):
    only_dec28(month)
    qbo, t = fake()
    assert sync.send(month, qbo).created == [DEC28]
    ledger_repo.reverse(month, 12, date(2026, 12, 28), reason="refund booked twice")
    built = sync.build(month, date(2026, 12, 28))
    assert built.written == ["TM-20261228-02"]
    assert sync.send(month, qbo).created == ["TM-20261228-02"]
    assert len(t.journals) == 2


def test_a_late_entry_dated_before_go_live_is_raised_for_a_person(month):
    sync.start(month, date(2026, 12, 1), "test")
    sync.build(month, date(2026, 12, 30))
    late = ledger_repo.reverse(month, 6, date(2026, 11, 30), reason="broker entry corrected").entry_id
    built = sync.build(month, date(2026, 12, 30))
    assert built.before_start == [late] and built.written == []
    assert f"qbo:before_start:{late}" in exceptions(month)
    assert sync.build(month, date(2026, 12, 30)).before_start == []         # raised once


# ---------------------------------------------------------------- send, against recordings

def test_sent_once_and_recorded(month):
    only_dec28(month)
    qbo, t, _ = client("success.json", values=values(month))
    assert sync.send(month, qbo).created == [DEC28]
    r = rows(month)[DEC28]
    assert (r["state"], r["external_id"]) == ("sent", "1482") and r["sent_at"]
    assert outcomes(month) == [("create", "created")]
    ref = month.execute("SELECT external_id FROM integration.external_ref WHERE local_key = :d", {"d": DEC28})
    assert ref[0]["external_id"] == "1482" and t.done
    assert sync.send(month, qbo).as_dict() == {}                             # nothing left to send


def test_a_timeout_then_found_is_not_sent_twice(month):
    only_dec28(month)
    qbo, t, _ = client("timeout_then_found.json", values=values(month))
    first = sync.send(month, qbo)
    assert first.unknown == [DEC28] and "did not answer" in first.stopped
    assert rows(month)[DEC28]["state"] == "unknown"
    second = sync.send(month, qbo)
    assert second.found == [DEC28] and rows(month)[DEC28]["external_id"] == "1482"
    assert len(t.creates()) == 1 and t.done
    assert outcomes(month) == [("create", "timed_out"), ("lookup", "found")]


def test_a_timeout_then_not_found_is_sent_again_with_the_same_requestid(month):
    only_dec28(month)
    qbo, t, _ = client("timeout_then_not_found.json", values=values(month))
    sync.send(month, qbo)
    assert sync.send(month, qbo).created == [DEC28]
    a, b = t.creates()
    assert a["query"]["requestid"] == b["query"]["requestid"] == rows(month)[DEC28]["request_id"]
    assert outcomes(month) == [("create", "timed_out"), ("lookup", "not_found"), ("create", "created")]


def test_an_expired_access_token_is_refreshed_and_the_rotated_token_kept(month):
    only_dec28(month)
    qbo, t, store = client("token_refresh.json", values=values(month))
    assert sync.send(month, qbo).created == [DEC28]
    assert [c.refresh_token for c in store.saved] == ["RT1-sandbox-0002"] and t.done


def test_closed_books_hold_the_journal_until_a_person_releases_it(month):
    only_dec28(month)
    qbo, _, _ = client("closed_period.json", values=values(month))
    assert sync.send(month, qbo).held == [DEC28]
    assert rows(month)[DEC28]["state"] == "held"
    assert outcomes(month) == [("close_date", "period_closed")]
    raised = exceptions(month)[f"qbo:period_closed:{DEC28}"]
    assert (raised["amount_minor"], raised["owner_role"], raised["stage"]) == (448500, "ap_clerk", "accounting")
    assert sync.release(month, DEC28) and not sync.release(month, DEC28)
    qbo, t = fake(close="2026-12-27")
    assert sync.send(month, qbo).created == [DEC28]


def test_a_look_alike_journal_holds_ours_back(month):
    only_dec28(month)
    qbo, _, _ = client("not_ours.json", values=values(month))
    sync.send(month, qbo)
    assert sync.send(month, qbo).held == [DEC28]
    assert f"qbo:not_ours:{DEC28}" in exceptions(month)
    assert outcomes(month)[-1] == ("lookup", "not_ours")


def test_a_rejected_journal_fails_and_is_raised(month):
    only_dec28(month)
    qbo, _, _ = client("rejected.json", values=values(month))
    assert sync.send(month, qbo).failed == [DEC28]
    assert rows(month)[DEC28]["state"] == "failed"
    assert "ValidationFault 2500" in sync.attempts(month, DEC28)[0]["detail"]
    assert f"qbo:rejected:{DEC28}" in exceptions(month)


def test_throttling_leaves_it_pending_and_a_5xx_makes_it_unknown(month):
    only_dec28(month)
    qbo, _, _ = client("throttled.json", values=values(month))
    assert "throttling" in sync.send(month, qbo).stopped
    assert rows(month)[DEC28]["state"] == "pending"
    qbo, _, _ = client("server_error.json", values=values(month))
    assert sync.send(month, qbo).unknown == [DEC28]
    assert rows(month)[DEC28]["state"] == "unknown"


def test_a_lost_connection_is_raised_once_and_nothing_moves(month):
    only_dec28(month)
    qbo, _, store = client("reconnect.json", values=values(month))
    assert "connected again" in sync.send(month, qbo).stopped
    assert rows(month)[DEC28]["state"] == "pending" and store.saved == []
    assert "qbo:reconnect" in exceptions(month)


# ---------------------------------------------------------------- a whole month, against the fake

def test_the_month_goes_in_date_order_and_a_lost_answer_never_doubles(month):
    sync.start(month, date(2026, 12, 1), "test")
    sync.build(month, date(2026, 12, 30))
    qbo, t = fake(on_create=["ok", "ok", "commit_then_timeout"])
    first = sync.send(month, qbo)
    assert first.created == ["TM-20261202-01", "TM-20261206-01"] and first.unknown == ["TM-20261209-01"]
    second = sync.send(month, qbo)
    assert second.found == ["TM-20261209-01"] and len(second.created) == 5
    assert len(t.journals) == 8 and len(t.creates()) == 8
    assert {r["state"] for r in sync.outbox(month)} == {"sent"}
    assert sum(int(r["total_minor"]) for r in sync.outbox(month)) == sum(
        round(float(je["TotalAmt"]) * 100) for je in t.journals.values())


def test_a_send_lost_before_quickbooks_saw_it_goes_once_on_the_next_run(month):
    only_dec28(month)
    qbo, t = fake(on_create=["timeout"])
    sync.send(month, qbo)
    assert sync.send(month, qbo).created == [DEC28] and len(t.journals) == 1


# ---------------------------------------------------------------- the record can't be rewritten

def test_attempts_claims_and_the_go_live_date_never_change(month):
    only_dec28(month)
    qbo, _ = fake()
    sync.send(month, qbo)
    for sql in ("UPDATE integration.sync_attempt SET outcome = 'not_found'",
                "DELETE FROM integration.synced_entry",
                "UPDATE integration.qbo_setting SET sync_from = '2026-01-01'",
                "DELETE FROM integration.outbox",
                "UPDATE integration.outbox SET state = 'pending'"):
        with pytest.raises(DatabaseError):
            month.execute(sql)


def test_an_outbox_body_is_fixed_once_written(month):
    only_dec28(month)
    with pytest.raises(DatabaseError):
        month.execute("UPDATE integration.outbox SET total_minor = 1")
    with pytest.raises(DatabaseError):
        month.execute("""UPDATE integration.outbox SET payload = jsonb_set(payload, '{seq}', '2')""")


# ---------------------------------------------------------------- the Lambda

def test_the_lambda_waits_for_go_live_then_sends_yesterday_and_before(month):
    from lambdas.qbo_sync import handler as h
    qbo, t = fake()
    assert "go-live" in h.run(month, qbo, {}, date(2026, 12, 31))["skipped"]
    with pytest.raises(ValueError):
        h.run(month, qbo, {"start": "2026-12-01"}, date(2026, 12, 31))
    out = h.run(month, qbo, {"start": "2026-12-01", "by": "kamran"}, date(2026, 12, 29))
    assert out["through"] == "2026-12-28" and out["created"][-1] == DEC28
    assert h.run(month, qbo, {}, date(2026, 12, 31))["created"] == ["TM-20261230-01"]
    with pytest.raises(ValueError):
        h.run(month, qbo, {"through": "2026-12-31"}, date(2026, 12, 31))
    assert h.run(month, qbo, {"release": DEC28}, date(2026, 12, 31)) == {
        "released": False, "reason": "no held journal with that number"}


def test_until_quickbooks_is_connected_the_outbox_still_fills(month):
    from lambdas.qbo_sync import handler as h
    blank = Credentials("REPLACE_ME", "REPLACE_ME", "REPLACE_ME", "REPLACE_ME")
    out = h.run(month, QuickBooks(MemoryStore(blank), transport=None),
                {"start": "2026-12-01", "by": "test"}, date(2026, 12, 31))
    assert out["skipped"] == "QuickBooks is not connected yet" and len(out["written"]) == 8
    assert {r["state"] for r in sync.outbox(month)} == {"pending"}
    assert books_sync.valid_doc_number(out["written"][0])
