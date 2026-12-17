"""Day 17: the running example's events posted to Postgres through the posting Lambda."""
import json

import pytest

from db import fx_repo, ledger_repo, posting_repo
from tests.conftest import load_json
from tests.support.fx import example_rates, rates_by_currency
from truemargin import posting
from truemargin.money import Money

pytest.importorskip("psycopg")


def envelopes():
    return load_json("ledger/shp_1042_events.json")["events"]


@pytest.fixture(autouse=True)
def _rates(db):
    fx_repo.store(db, example_rates())


@pytest.fixture()
def lam(db, monkeypatch):
    import lambdas.posting.handler as h
    monkeypatch.setattr(h, "_db", db)
    return h.handler


def sqs(*envs):
    return {"Records": [{"messageId": f"m{i}", "body": json.dumps(e)} for i, e in enumerate(envs)]}


def usd(s):
    return Money.of(s, "USD")


def test_the_whole_journal_posts_and_ties(db, lam):
    for env in envelopes():
        assert lam(sqs(env)) == {"batchItemFailures": []}
    tb = ledger_repo.tb_json(ledger_repo.trial_balance(db))
    assert tb["balanced"] and tb["total_debit"] == tb["total_credit"]
    bal = {a["code"]: a["balance"] for a in tb["accounts"]}
    assert bal == {"1000": "-15705.26", "1200": "0.00", "1210": "0.00", "1300": "0.00", "1310": "30133.45",
                   "1320": "110.00", "2000": "10207.18", "2010": "4331.01", "2100": "0.00", "2110": "0.00"}
    assert posting_repo.LedgerFacts(db).foreign("2010") == Money.of("31010.00", "CNY")
    assert db.execute("SELECT count(*) AS n FROM ledger.journal_entry")[0]["n"] == 8


def test_db_and_pure_journal_agree(db):
    j = posting.Journal(rates=rates_by_currency())
    for env in envelopes():
        ev = posting.Event.from_eventbridge(env)
        pure = j.post(ev)
        posted = posting_repo.post_event(db, ev)
        assert ledger_repo.get(db, posted.entry_id).lines == pure.lines


def test_redelivery_after_the_facts_moved_is_a_replay(db, lam):
    for env in envelopes():
        lam(sqs(env))
    receipt = envelopes()[6]
    assert posting_repo.post_event(db, posting.Event.from_eventbridge(receipt)).replayed
    assert lam(sqs(receipt)) == {"batchItemFailures": []}
    assert db.execute("SELECT count(*) AS n FROM ledger.journal_entry")[0]["n"] == 8


def test_a_receipt_before_the_loading_goes_back_to_the_queue(db, lam):
    evs = envelopes()
    assert lam(sqs(evs[6])) == {"batchItemFailures": [{"itemIdentifier": "m0"}]}
    for env in evs[:6]:
        lam(sqs(env))
    assert lam(sqs(evs[6])) == {"batchItemFailures": []}
    assert ledger_repo.balance(db, "1300") == usd("0.00")


def test_events_put_all_at_once_post_in_any_order(db, lam):
    pending = list(reversed(envelopes()))
    for _ in range(100):
        failed = lam(sqs(*pending[:1]))["batchItemFailures"]
        pending = pending[1:] + (pending[:1] if failed else [])
        if not pending:
            break
    assert not pending
    tb = ledger_repo.tb_json(ledger_repo.trial_balance(db))
    bal = {a["code"]: a["balance"] for a in tb["accounts"]}
    assert (bal["1310"], bal["2000"], bal["2010"]) == ("30133.45", "10207.18", "4331.01")


def test_a_bad_event_becomes_an_exception_once_and_is_not_retried(db, lam):
    bad = {**envelopes()[0], "detail": {**envelopes()[0]["detail"]}}
    del bad["detail"]["amount"]
    assert lam(sqs(bad)) == {"batchItemFailures": []}
    assert lam(sqs(bad)) == {"batchItemFailures": []}
    rows = db.execute("SELECT type, stage, owner_role, po_number, evidence FROM ops.exception")
    assert len(rows) == 1
    r = rows[0]
    assert (r["type"], r["stage"], r["owner_role"], r["po_number"]) == ("posting_refused", "ledger", "controller",
                                                                        "PO-1042")
    ev = r["evidence"] if isinstance(r["evidence"], dict) else json.loads(r["evidence"])
    assert "amount" in ev["reason"]
    assert db.execute("SELECT count(*) AS n FROM ledger.journal_entry")[0]["n"] == 0


def test_same_event_id_different_content_is_an_exception(db, lam):
    lam(sqs(envelopes()[0]))
    changed = {**envelopes()[0], "detail": {**envelopes()[0]["detail"], "paid_on": "2026-09-06"}}
    lam(sqs(changed))
    assert db.execute("SELECT count(*) AS n FROM ledger.journal_entry")[0]["n"] == 1
    r = db.execute("SELECT title FROM ops.exception")[0]
    assert "other content" in r["title"]


def test_foreign_events_are_ignored(db, lam):
    assert lam(sqs({"id": "x", "source": "aws.s3", "detail-type": "Object Created", "detail": {}})) == \
        {"batchItemFailures": []}
    assert db.execute("SELECT count(*) AS n FROM ops.exception")[0]["n"] == 0
