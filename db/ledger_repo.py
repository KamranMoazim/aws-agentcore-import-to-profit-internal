"""Post journal entries. One transaction per entry; the database re-checks the balance at commit.

Posting is idempotent: the same key with the same content returns the entry posted the first
time (replayed=True); the same key with different content is refused. That is what lets an
event be delivered twice, or a Lambda be retried after a timeout, without booking twice.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from db.executor import DatabaseError, Executor
from truemargin import ledger
from truemargin.money import Money


class NotFound(Exception):
    pass


class KeyReused(Exception):
    """Same idempotency key, different content: a bug or a forged replay, never a retry."""


class AlreadyReversed(Exception):
    pass


class Refused(Exception):
    """The database refused the entry (unbalanced, append-only, unknown account)."""


@dataclass(frozen=True)
class Posted:
    entry_id: int
    replayed: bool


def seed_chart(db: Executor, chart: tuple[ledger.Account, ...] = ledger.CHART) -> None:
    """Create the chart of accounts. Names and descriptions may change; type and currency may not."""
    with db.transaction() as tx:
        for a in chart:
            tx.execute("""
                INSERT INTO ledger.account (code, name, type, currency, contra, revalue, description)
                VALUES (:code, :name, :type, :cur, :contra, :reval, :descr)
                ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name, description = EXCLUDED.description""",
                {"code": a.code, "name": a.name, "type": a.type.value, "cur": a.currency,
                 "contra": a.contra, "reval": a.revalue, "descr": a.description})
            row = tx.execute("SELECT type, currency FROM ledger.account WHERE code = :c", {"c": a.code})[0]
            if row["type"] != a.type.value or row["currency"].strip() != a.currency:
                raise Refused(f"account {a.code} exists as {row['type']} in {row['currency']}; "
                              f"open a new account instead of changing it")


def post(db: Executor, entry: ledger.Entry) -> Posted:
    ledger.validate(entry)
    h = entry.request_hash()
    try:
        with db.transaction() as tx:
            rows = tx.execute("""
                INSERT INTO ledger.journal_entry (idempotency_key, request_hash, entry_date, description,
                                                  source, source_ref, reversal_of)
                VALUES (:key, :hash, :d, :descr, :src, :ref, :rev)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id""",
                {"key": entry.key, "hash": h, "d": entry.entry_date, "descr": entry.description,
                 "src": entry.source, "ref": entry.source_ref, "rev": entry.reversal_of})
            if not rows:
                first = tx.execute("SELECT id, request_hash FROM ledger.journal_entry WHERE idempotency_key = :k",
                                   {"k": entry.key})[0]
                if first["request_hash"] != h:
                    raise KeyReused(f"key {entry.key} was used for a different entry (#{first['id']})")
                return Posted(int(first["id"]), True)
            entry_id = int(rows[0]["id"])
            for n, ln in enumerate(entry.lines, 1):
                tx.execute("""
                    INSERT INTO ledger.journal_line (entry_id, line_no, account_code, side, currency, amount_minor,
                        functional_minor, memo, po_number, shipment_ref, supplier_code, sku)
                    VALUES (:e, :n, :acct, :side, :cur, :amt, :fn, :memo, :po, :shp, :sup, :sku)""",
                    {"e": entry_id, "n": n, "acct": ln.account, "side": ln.side.value,
                     "cur": ln.amount.currency, "amt": ln.amount.minor, "fn": ln.usd.minor, "memo": ln.memo,
                     "po": ln.po_number, "shp": ln.shipment_ref, "sup": ln.supplier_code, "sku": ln.sku})
            return Posted(entry_id, False)
    except DatabaseError as e:
        if e.kind == "unique" and "reversal_of" in str(e):
            raise AlreadyReversed(f"entry #{entry.reversal_of} has already been reversed") from e
        raise Refused(str(e)) from e


def get(db: Executor, entry_id: int) -> ledger.Entry:
    head = db.execute("""
        SELECT id, idempotency_key, entry_date, description, source, source_ref, reversal_of
        FROM ledger.journal_entry WHERE id = :id""", {"id": entry_id})
    if not head:
        raise NotFound(f"journal entry #{entry_id}")
    h = head[0]
    return ledger.Entry(
        key=h["idempotency_key"], entry_date=date.fromisoformat(h["entry_date"]), description=h["description"],
        lines=tuple(_line(r) for r in db.execute("""
            SELECT * FROM ledger.journal_line WHERE entry_id = :id ORDER BY line_no""", {"id": entry_id})),
        source=h["source"], source_ref=h["source_ref"],
        reversal_of=int(h["reversal_of"]) if h["reversal_of"] is not None else None)


def find(db: Executor, key: str) -> int | None:
    rows = db.execute("SELECT id FROM ledger.journal_entry WHERE idempotency_key = :k", {"k": key})
    return int(rows[0]["id"]) if rows else None


def reverse(db: Executor, entry_id: int, on: date, key: str | None = None, reason: str = "") -> Posted:
    original = get(db, entry_id)
    if original.reversal_of is not None:
        raise Refused(f"#{entry_id} is itself a reversal; post the entry again instead")
    return post(db, ledger.reverse(original, entry_id, on, key, reason))


def _line(r: dict) -> ledger.Line:
    cur = r["currency"].strip()
    amount = Money(int(r["amount_minor"]), cur)
    fn = Money(int(r["functional_minor"]), ledger.FUNCTIONAL) if cur != ledger.FUNCTIONAL else None
    return ledger.Line(r["account_code"], ledger.Side(r["side"]), amount, fn, r["memo"], r["po_number"],
                       r["shipment_ref"], r["supplier_code"], r["sku"])


def lines(db: Executor, *, to: date | None = None, since: date | None = None, account: str | None = None,
          shipment_ref: str | None = None, po_number: str | None = None) -> list[ledger.Line]:
    rows = db.execute("""
        SELECT l.* FROM ledger.journal_line l JOIN ledger.journal_entry e ON e.id = l.entry_id
        WHERE (CAST(:to AS date) IS NULL OR e.entry_date <= CAST(:to AS date))
          AND (CAST(:since AS date) IS NULL OR e.entry_date >= CAST(:since AS date))
          AND (CAST(:acct AS text) IS NULL OR l.account_code = CAST(:acct AS text))
          AND (CAST(:shp AS text) IS NULL OR l.shipment_ref = CAST(:shp AS text))
          AND (CAST(:po AS text) IS NULL OR l.po_number = CAST(:po AS text))
        ORDER BY e.entry_date, e.id, l.line_no""",
        {"to": to, "since": since, "acct": account, "shp": shipment_ref, "po": po_number})
    return [_line(r) for r in rows]


def trial_balance(db: Executor, as_of: date | None = None) -> list[ledger.Balance]:
    return ledger.trial_balance(lines(db, to=as_of))


def balance(db: Executor, account: str, as_of: date | None = None, **dims) -> Money:
    """An account's balance on its normal side, in USD."""
    acct = ledger.ACCOUNTS[account]
    tb = ledger.trial_balance(lines(db, to=as_of, account=account, **dims))
    return Money(tb[0].balance if tb else 0, ledger.FUNCTIONAL) if acct else Money(0, ledger.FUNCTIONAL)


def tb_json(balances: list[ledger.Balance]) -> dict:
    dr = sum(b.debits for b in balances)
    cr = sum(b.credits for b in balances)
    to = lambda m: str(Money(m, ledger.FUNCTIONAL).as_decimal())  # noqa: E731
    return {
        "currency": ledger.FUNCTIONAL,
        "accounts": [{"code": b.account.code, "name": b.account.name, "type": b.account.type.value,
                      "debit": to(b.debits), "credit": to(b.credits), "balance": to(b.balance),
                      "normal_side": b.account.normal_side.value} for b in balances],
        "total_debit": to(dr), "total_credit": to(cr), "balanced": dr == cr,
    }
