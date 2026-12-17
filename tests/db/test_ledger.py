"""Day 16: the ledger rules hold in Postgres even when the Python checks are skipped."""
import json
from datetime import date

import pytest

from db import ledger_repo
from db.executor import DatabaseError
from tests.conftest import load_json
from truemargin import ledger
from truemargin.ledger import Entry, Line, Side
from truemargin.money import Money

pytest.importorskip("psycopg")

D, C = Side.DEBIT, Side.CREDIT


def usd(s):
    return Money.of(s, "USD")


def deposit(key="manual:deposit:PO-1042", amount="4152.00"):
    return Entry(key, date(2026, 9, 5), "30% deposit to Foshan Lianyi for PO-1042",
                 (Line("1200", D, usd(amount), po_number="PO-1042", supplier_code="FSLY"),
                  Line("1000", C, usd(amount), po_number="PO-1042")))


def raw_entry(tx, key, lines, reversal_of=None):
    """Insert straight into the tables, skipping truemargin.ledger.validate."""
    eid = tx.execute("""INSERT INTO ledger.journal_entry (idempotency_key, request_hash, entry_date, description,
                        reversal_of) VALUES (:k, :h, '2026-09-05', 'raw', :r) RETURNING id""",
                     {"k": key, "h": "0" * 64, "r": reversal_of})[0]["id"]
    for n, (acct, side, cur, amt, fn) in enumerate(lines, 1):
        tx.execute("""INSERT INTO ledger.journal_line (entry_id, line_no, account_code, side, currency, amount_minor,
                      functional_minor) VALUES (:e, :n, :a, :s, :c, :amt, :fn)""",
                   {"e": eid, "n": n, "a": acct, "s": side, "c": cur, "amt": amt, "fn": fn})
    return eid


def test_chart_in_the_database_is_the_chart_in_code(db):
    rows = db.execute("SELECT code, name, type, currency, contra, revalue, normal_side, description "
                      "FROM ledger.account ORDER BY code")
    assert [(r["code"], r["name"], r["type"], r["currency"].strip(), r["contra"], r["revalue"], r["normal_side"],
             r["description"]) for r in rows] == [
        (a.code, a.name, a.type.value, a.currency, a.contra, a.revalue, a.normal_side.value, a.description)
        for a in ledger.CHART]


def test_seed_chart_is_idempotent_and_refuses_retyping(db):
    ledger_repo.seed_chart(db)
    bad = ledger.Account("2010", "Accounts payable - CNY", ledger.AccountType.LIABILITY)   # USD now
    with pytest.raises(ledger_repo.Refused, match="open a new account"):
        ledger_repo.seed_chart(db, (bad,))


def test_post_and_read_back(db):
    posted = ledger_repo.post(db, deposit())
    assert not posted.replayed
    back = ledger_repo.get(db, posted.entry_id)
    assert back.lines == deposit().lines
    assert ledger_repo.balance(db, "1200") == usd("4152.00")
    assert ledger_repo.balance(db, "1200", po_number="PO-1042") == usd("4152.00")
    assert ledger_repo.balance(db, "1200", po_number="PO-1043") == usd("0.00")


def test_same_key_same_content_replays_the_first_entry(db):
    first = ledger_repo.post(db, deposit())
    again = ledger_repo.post(db, deposit())
    assert again == ledger_repo.Posted(first.entry_id, True)
    assert db.execute("SELECT count(*) AS n FROM ledger.journal_entry")[0]["n"] == 1


def test_same_key_different_content_is_refused(db):
    ledger_repo.post(db, deposit())
    with pytest.raises(ledger_repo.KeyReused):
        ledger_repo.post(db, deposit(amount="4125.00"))
    assert ledger_repo.balance(db, "1200") == usd("4152.00")


def test_database_refuses_an_unbalanced_entry_at_commit(db):
    with pytest.raises(DatabaseError, match="does not balance") as e:
        with db.transaction() as tx:
            raw_entry(tx, "raw:1", [("1200", "debit", "USD", 415200, 415200), ("1000", "credit", "USD", 412500, 412500)])
    assert e.value.kind == "check"
    assert db.execute("SELECT count(*) AS n FROM ledger.journal_entry")[0]["n"] == 0


def test_database_refuses_a_one_sided_entry(db):
    with pytest.raises(DatabaseError, match="one debit and one credit"):
        with db.transaction() as tx:
            raw_entry(tx, "raw:2", [("1200", "debit", "USD", 100, 100), ("1300", "debit", "USD", 100, 100)])


def test_database_refuses_a_usd_line_on_a_cny_account(db):
    import psycopg
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with db.transaction() as tx:
            raw_entry(tx, "raw:3", [("2010", "credit", "USD", 100, 100), ("1300", "debit", "USD", 100, 100)])


def test_database_refuses_two_amounts_on_a_usd_line(db):
    with pytest.raises(DatabaseError):
        with db.transaction() as tx:
            raw_entry(tx, "raw:4", [("1300", "debit", "USD", 100, 101), ("2000", "credit", "USD", 101, 101)])


def test_a_cny_entry_balances_in_usd(db):
    e = ledger.from_json(load_json("ledger/deposit_po1043.json"))
    posted = ledger_repo.post(db, e)
    assert ledger_repo.get(db, posted.entry_id).lines == e.lines
    row = db.execute("SELECT * FROM ledger.account_balance WHERE code = '1210'")[0]
    assert (int(row["debit_minor"]), int(row["net_amount_minor"])) == (186526, 1329000)


@pytest.mark.parametrize("sql", [
    "UPDATE ledger.journal_line SET amount_minor = 1",
    "DELETE FROM ledger.journal_line",
    "UPDATE ledger.journal_entry SET description = 'edited'",
    "DELETE FROM ledger.journal_entry",
    "TRUNCATE ledger.journal_line",
    "TRUNCATE ledger.journal_entry CASCADE",
])
def test_journal_is_append_only(db, sql):
    ledger_repo.post(db, deposit())
    with pytest.raises(DatabaseError, match="append-only"):
        db.execute(sql)
    assert ledger_repo.balance(db, "1200") == usd("4152.00")


def test_reverse_once_and_the_books_net_to_zero(db):
    first = ledger_repo.post(db, deposit())
    rev = ledger_repo.reverse(db, first.entry_id, date(2026, 9, 6), reason="paid twice by mistake")
    assert ledger_repo.get(db, rev.entry_id).reversal_of == first.entry_id
    assert ledger_repo.balance(db, "1200") == usd("0.00")
    # the same request again is a replay, not a second reversal
    assert ledger_repo.reverse(db, first.entry_id, date(2026, 9, 6), reason="paid twice by mistake").replayed
    with pytest.raises(ledger_repo.AlreadyReversed):
        ledger_repo.reverse(db, first.entry_id, date(2026, 9, 7), key="reversal:again")
    with pytest.raises(ledger_repo.Refused, match="itself a reversal"):
        ledger_repo.reverse(db, rev.entry_id, date(2026, 9, 7))


def test_database_refuses_a_reversal_that_does_not_mirror(db):
    first = ledger_repo.post(db, deposit())
    with pytest.raises(DatabaseError, match="does not mirror"):
        with db.transaction() as tx:
            raw_entry(tx, "raw:rev", [("1000", "debit", "USD", 100, 100), ("1200", "credit", "USD", 100, 100)],
                      reversal_of=first.entry_id)


def test_trial_balance_as_of_a_date(db):
    ledger_repo.post(db, deposit())
    later = Entry("manual:owner:1", date(2026, 10, 1), "Owner puts in cash",
                  (Line("1000", D, usd("20000.00")), Line("3000", C, usd("20000.00"))))
    ledger_repo.post(db, later)
    sept = ledger_repo.tb_json(ledger_repo.trial_balance(db, date(2026, 9, 30)))
    assert sept["balanced"] and sept["total_debit"] == "4152.00"
    oct_ = ledger_repo.tb_json(ledger_repo.trial_balance(db, date(2026, 10, 31)))
    assert oct_["balanced"] and oct_["total_debit"] == "24152.00"
    cash = next(a for a in oct_["accounts"] if a["code"] == "1000")
    assert cash["balance"] == "15848.00"


# ---- the API handler ----------------------------------------------------------------------

@pytest.fixture()
def api(db, monkeypatch):
    import lambdas.ledger_api.handler as h
    monkeypatch.setattr(h, "_db", db)
    return h.handler


def call(api, route, body=None, headers=None, path=None, query=None):
    r = api({"routeKey": route, "body": json.dumps(body) if body is not None else None,
             "headers": headers or {}, "pathParameters": path or {}, "queryStringParameters": query})
    return r["statusCode"], json.loads(r["body"]), r["headers"]


def test_api_posts_replays_and_refuses(api):
    body = load_json("ledger/deposit_po1043.json")
    body.pop("key")
    code, out, _ = call(api, "POST /journal-entries", body)
    assert code == 400 and "Idempotency-Key" in out["errors"][0]
    code, out, _ = call(api, "POST /journal-entries", body, {"Idempotency-Key": "manual:deposit:PO-1043"})
    assert code == 201 and out["debits"] == out["credits"] == "1865.26"
    code, again, hdr = call(api, "POST /journal-entries", body, {"idempotency-key": "manual:deposit:PO-1043"})
    assert code == 200 and hdr["Idempotent-Replayed"] == "true" and again["id"] == out["id"]
    changed = {**body, "description": "something else"}
    code, err, _ = call(api, "POST /journal-entries", changed, {"Idempotency-Key": "manual:deposit:PO-1043"})
    assert code == 409
    unbalanced = {**body, "lines": [body["lines"][0], {**body["lines"][1], "amount": "1865.00"}]}
    code, err, _ = call(api, "POST /journal-entries", unbalanced, {"Idempotency-Key": "manual:x:1"})
    assert code == 422 and "differ by 0.26" in err["errors"][0]


def test_api_reads_reverses_and_reports(api):
    body = load_json("ledger/deposit_po1042.json")
    _, out, _ = call(api, "POST /journal-entries", body, {"Idempotency-Key": "manual:deposit:PO-1042"})
    eid = str(out["id"])
    code, got, _ = call(api, "GET /journal-entries/{entryId}", path={"entryId": eid})
    assert code == 200 and got["lines"][0]["amount_minor"] == 415200
    assert call(api, "GET /journal-entries/{entryId}", path={"entryId": "999"})[0] == 404
    code, rev, _ = call(api, "POST /journal-entries/{entryId}/reversals", {"entry_date": "2026-09-06"},
                        path={"entryId": eid})
    assert code == 201 and rev["reversal_of"] == int(eid)
    code, _, _ = call(api, "POST /journal-entries/{entryId}/reversals", {"entry_date": "2026-09-07"},
                      {"Idempotency-Key": "reversal:other"}, path={"entryId": eid})
    assert code == 409
    code, tb, _ = call(api, "GET /trial-balance", query={"as_of": "2026-09-30"})
    assert code == 200 and tb["balanced"] and tb["total_debit"] == "8304.00"
    assert call(api, "GET /trial-balance", query={"as_of": "30/09/2026"})[0] == 400


def test_database_refuses_an_entry_with_no_lines(db):
    with pytest.raises(DatabaseError, match="one debit and one credit"):
        with db.transaction() as tx:
            raw_entry(tx, "raw:empty", [])


def test_api_the_two_deposits_as_in_the_article(api):
    for name, key in (("deposit_po1042", "manual:deposit:PO-1042"), ("deposit_po1043", "manual:deposit:PO-1043")):
        body = load_json(f"ledger/{name}.json")
        body.pop("key", None)
        assert call(api, "POST /journal-entries", body, {"Idempotency-Key": key})[0] == 201
    wrong = load_json("ledger/deposit_po1042.json")
    wrong["lines"] = [{"account": "2010", "side": "debit", "currency": "USD", "amount": "1.00"},
                      {"account": "1000", "side": "credit", "amount": "1.00"}]
    code, err, _ = call(api, "POST /journal-entries", wrong, {"Idempotency-Key": "manual:wrong:1"})
    assert code == 422 and "kept in CNY" in err["errors"][0]
    _, tb, _ = call(api, "GET /trial-balance", query={"as_of": "2026-09-30"})
    assert tb["balanced"] and tb["total_debit"] == "6017.26"
    assert next(a for a in tb["accounts"] if a["code"] == "1000")["balance"] == "-6017.26"
