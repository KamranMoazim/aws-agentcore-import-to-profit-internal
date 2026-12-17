"""Migrations on a real Postgres 16, and the totals check the database does at commit."""
import pytest

from db import migrate
from db.executor import DatabaseError, PsycopgExecutor
from tests.conftest import reset_schema


def test_apply_is_idempotent(pg_conn):
    reset_schema(pg_conn)
    ex = PsycopgExecutor(pg_conn)
    assert migrate.apply(ex) == [m.version for m in migrate.load()]
    assert migrate.apply(ex) == []
    tables = {r["t"] for r in ex.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables "
        "WHERE table_schema IN ('master','purchasing')")}
    assert {"master.supplier", "master.sku", "master.supplier_item", "purchasing.purchase_order",
            "purchasing.po_line", "purchasing.po_payment_term"} <= tables


def test_refuses_an_edited_migration(pg_conn, tmp_path):
    reset_schema(pg_conn)
    ex = PsycopgExecutor(pg_conn)
    (tmp_path / "V001__x.sql").write_text("CREATE SCHEMA scratch;")
    migrate.apply(ex, tmp_path)
    (tmp_path / "V001__x.sql").write_text("CREATE SCHEMA scratch2;")
    with pytest.raises(migrate.MigrationError, match="changed after it was applied"):
        migrate.apply(ex, tmp_path)


def _header(db, total):
    sup = db.execute("SELECT id FROM master.supplier WHERE code = 'FSLY'")[0]["id"]
    return db.execute("""
        INSERT INTO purchasing.purchase_order (po_number, supplier_id, incoterm, named_place, currency,
                                               total_minor, order_date)
        VALUES ('PO-9001', :s, 'FOB', 'Yantian', 'USD', :t, '2026-09-01') RETURNING id""",
                      {"s": sup, "t": total})[0]["id"]


def _line(db, po_id, qty, price):
    item = db.execute("SELECT id FROM master.supplier_item WHERE code = 'LY-LP-2210'")[0]["id"]
    db.execute("""INSERT INTO purchasing.po_line (po_id, line_no, supplier_item_id, description, quantity, uom,
                  unit_price_minor) VALUES (:p, 1, :i, 'lamp', :q, 'PC', :pr)""",
               {"p": po_id, "i": item, "q": qty, "pr": price})


def _terms(db, po_id, dep, bal):
    for seq, kind, bp, amt, due in ((1, "deposit", 3000, dep, "on_order"), (2, "balance", 7000, bal, "against_bl_copy")):
        db.execute("""INSERT INTO purchasing.po_payment_term (po_id, seq, kind, percent_bp, amount_minor, due)
                      VALUES (:p, :s, :k, :bp, :a, :d)""", {"p": po_id, "s": seq, "k": kind, "bp": bp, "a": amt, "d": due})


def test_database_accepts_a_po_that_adds_up(db):
    with db.transaction() as tx:
        po = _header(tx, 220000)
        _line(tx, po, 100, 2200)
        _terms(tx, po, 66000, 154000)
    assert db.execute("SELECT line_total_minor FROM purchasing.po_line")[0]["line_total_minor"] == 220000


def test_database_refuses_lines_that_do_not_match_the_total(db):
    with pytest.raises(DatabaseError, match="lines add up to 220000 but the total is 200000"):
        with db.transaction() as tx:
            po = _header(tx, 200000)
            _line(tx, po, 100, 2200)
            _terms(tx, po, 60000, 140000)
    assert db.execute("SELECT count(*) AS n FROM purchasing.purchase_order")[0]["n"] == 0


def test_database_refuses_instalments_that_lose_a_cent(db):
    with pytest.raises(DatabaseError, match="payment terms"):
        with db.transaction() as tx:
            po = _header(tx, 220000)
            _line(tx, po, 100, 2200)
            _terms(tx, po, 66000, 153999)


def test_database_refuses_a_po_without_lines(db):
    with pytest.raises(DatabaseError, match="no lines"):
        with db.transaction() as tx:
            po = _header(tx, 0)
            _terms(tx, po, 0, 0)


def test_unknown_incoterm_is_refused(db):
    sup = db.execute("SELECT id FROM master.supplier WHERE code = 'FSLY'")[0]["id"]
    with pytest.raises(DatabaseError):
        db.execute("""INSERT INTO purchasing.purchase_order (po_number, supplier_id, incoterm, named_place,
                      currency, total_minor, order_date) VALUES ('PO-9002', :s, 'FOB Shanghai', 'x', 'USD', 0,
                      '2026-09-01')""", {"s": sup})
