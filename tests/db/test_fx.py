"""Day 18: rates in master.fx_rate, month-end revaluation and the realized FX on the yuan payment."""
import json
from datetime import date
from decimal import Decimal

import pytest

from db import fx_repo, ledger_repo, posting_repo
from integrations.frankfurter.client import Rate
from tests.conftest import load_json
from tests.support.fx import example_rates, recorded
from truemargin import posting
from truemargin.money import Money

pytest.importorskip("psycopg")


def usd(s):
    return Money.of(s, "USD")


def post_all(db, name):
    for env in load_json(f"ledger/{name}")["events"]:
        posting_repo.post_event(db, posting.Event.from_eventbridge(env))


@pytest.fixture()
def loaded(db):
    fx_repo.store(db, example_rates())
    post_all(db, "shp_1042_events.json")
    return db


def test_rates_are_stored_once_and_a_changed_value_is_reported(db):
    first = fx_repo.store(db, example_rates())
    assert first.inserted == len(example_rates()) and not first.conflicts
    again = fx_repo.store(db, example_rates())
    assert (again.inserted, again.already, again.conflicts) == (0, len(example_rates()), [])
    moved = Rate(date(2026, 10, 23), "USD", "CNY", Decimal("7.17"), "ECB")
    assert fx_repo.store(db, [moved]).conflicts == ["USD/CNY 2026-10-23: stored 7.16, now published 7.17"]
    assert fx_repo.rate_on(db, "CNY", date(2026, 10, 24)).rate == Decimal("7.16")


def test_published_rates_cannot_be_changed_or_deleted(db):
    fx_repo.store(db, example_rates())
    for sql in ("UPDATE master.fx_rate SET rate = 7 WHERE rate_date = '2026-10-23'",
                "DELETE FROM master.fx_rate WHERE rate_date = '2026-10-23'"):
        with pytest.raises(Exception, match="keeps published rates"):
            with db.transaction() as tx:
                tx.execute(sql)


def test_rate_on_looks_back_a_week_at_most(db):
    fx_repo.store(db, example_rates())
    assert fx_repo.rate_on(db, "CNY", date(2026, 10, 25)).rate_date == date(2026, 10, 23)
    assert fx_repo.rate_on(db, "CNY", date(2026, 11, 15)) is None


def test_the_balance_is_booked_at_the_invoice_date_rate(loaded):
    assert ledger_repo.balance(loaded, "2010") == usd("4331.01")


def test_october_and_november_revaluations(loaded):
    (oct_,) = fx_repo.revalue(loaded, date(2026, 10, 31))
    assert (oct_.rate.rate, oct_.rate.rate_date, oct_.replayed) == (Decimal("7.122"), date(2026, 10, 30), False)
    assert ledger_repo.balance(loaded, "2010") == usd("4354.11")
    assert ledger_repo.balance(loaded, "7010") == usd("23.10")
    assert posting_repo.LedgerFacts(loaded).foreign("2010") == Money.of("31010.00", "CNY")
    fx_repo.revalue(loaded, date(2026, 11, 30))
    assert ledger_repo.balance(loaded, "2010") == usd("4337.67")
    assert ledger_repo.balance(loaded, "7010") == usd("6.66")
    assert ledger_repo.balance(loaded, "1210") == usd("0.00")
    (again,) = fx_repo.revalue(loaded, date(2026, 10, 31))
    assert (again.entry_id, again.replayed) == (oct_.entry_id, True)
    assert ledger_repo.balance(loaded, "2010") == usd("4337.67")


def test_the_payment_after_both_revaluations_realizes_the_rest(loaded):
    fx_repo.revalue(loaded, date(2026, 10, 31))
    fx_repo.revalue(loaded, date(2026, 11, 30))
    post_all(loaded, "brightway_payment.json")
    assert ledger_repo.balance(loaded, "2010") == usd("0.00")
    assert posting_repo.LedgerFacts(loaded).foreign("2010") == Money.of("0.00", "CNY")
    assert ledger_repo.balance(loaded, "7000") == usd("26.86")
    assert ledger_repo.balance(loaded, "7010") == usd("6.66")
    assert ledger_repo.balance(loaded, "1310") == usd("30133.45")
    tb = ledger_repo.tb_json(ledger_repo.trial_balance(loaded))
    assert tb["balanced"]


def test_december_has_nothing_left_to_revalue(loaded):
    post_all(loaded, "brightway_payment.json")
    fx_repo.store(loaded, [Rate(date(2026, 12, 31), "USD", "CNY", Decimal("7.2"), "ECB")])
    (dec,) = fx_repo.revalue(loaded, date(2026, 12, 31))
    assert dec.entry_id is None


def test_the_database_refuses_a_zero_dollar_line(loaded):
    with pytest.raises(Exception, match="journal_line_.*_check"):
        with loaded.transaction() as tx:
            entry_id = tx.execute("""INSERT INTO ledger.journal_entry (idempotency_key, request_hash, entry_date,
                                     description) VALUES ('t:zero', repeat('a', 64), '2026-10-31', 'zero')
                                     RETURNING id""")[0]["id"]
            for side in ("debit", "credit"):
                tx.execute("""INSERT INTO ledger.journal_line (entry_id, line_no, account_code, side, currency,
                              amount_minor, functional_minor) VALUES (:e, :n, '1000', :s, 'USD', 0, 0)""",
                           {"e": entry_id, "n": 1 if side == "debit" else 2, "s": side})


def test_revalue_without_a_rate_waits_or_fetches(db):
    with pytest.raises(posting.NotReady):
        fx_repo.revalue(db, date(2026, 10, 31))
    client, t = recorded("rates_2026-10-24_2026-10-31.json")
    (r,) = fx_repo.revalue(db, date(2026, 10, 31), client)
    assert t.done and r.rate.rate == Decimal("7.122") and r.entry_id is None


def test_the_rates_lambda_backfills_and_reruns_are_harmless(db):
    from lambdas.fx_rates.handler import run
    client, _ = recorded("rates_2026-10-17_2026-10-24.json")
    out = run(db, client, {"from": "2026-10-17", "to": "2026-10-24"}, date(2026, 12, 17))
    assert (out["inserted"], out["conflicts"]) == (5, [])
    client, _ = recorded("rates_2026-10-17_2026-10-24.json")
    assert run(db, client, {"from": "2026-10-17", "to": "2026-10-24"}, date(2026, 12, 17))["already"] == 5
    with pytest.raises(ValueError):
        run(db, client, {"from": "2025-01-01", "to": "2026-12-17"}, date(2026, 12, 17))


def test_the_revalue_lambda_defaults_to_last_month(loaded):
    from lambdas.fx_revalue.handler import run
    out = run(loaded, None, {}, date(2026, 11, 1))
    assert out["month_end"] == "2026-10-31"
    assert out["accounts"][0]["account"] == "2010" and out["accounts"][0]["rate"] == "7.122"
    assert json.dumps(out)
