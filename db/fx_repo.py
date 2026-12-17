"""Exchange rates in master.fx_rate, and the month-end revaluation of yuan payables (day 18)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from db import ledger_repo
from db.executor import Executor
from db.posting_repo import LOCK
from integrations.frankfurter.client import PROVIDER, FrankfurterClient, Rate
from truemargin import fx, ledger, posting
from truemargin.money import Money

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Stored:
    inserted: int
    already: int
    conflicts: list[str]


def store(db: Executor, rates: list[Rate]) -> Stored:
    """Insert published rates once. A different value for a day already stored is reported,
    never written over: an entry may already have been booked at the first one."""
    inserted, already, conflicts = 0, 0, []
    for r in rates:
        rows = db.execute("""
            INSERT INTO master.fx_rate (provider, base, quote, rate_date, rate)
            VALUES (:p, :b, :q, :d, :r)
            ON CONFLICT (provider, base, quote, rate_date) DO NOTHING
            RETURNING rate_date""", {"p": r.provider, "b": r.base, "q": r.quote, "d": r.rate_date, "r": r.rate})
        if rows:
            inserted += 1
            continue
        already += 1
        have = Decimal(str(db.execute("""
            SELECT rate FROM master.fx_rate WHERE provider = :p AND base = :b AND quote = :q AND rate_date = :d""",
            {"p": r.provider, "b": r.base, "q": r.quote, "d": r.rate_date})[0]["rate"])).normalize()
        if have != r.rate:
            conflicts.append(f"{r.base}/{r.quote} {r.rate_date}: stored {have}, now published {r.rate}")
    for c in conflicts:
        log.warning("rate differs from the one stored: %s", c)
    return Stored(inserted, already, conflicts)


def rate_on(db: Executor, quote: str, on: date, base: str = "USD", provider: str = PROVIDER,
            max_age_days: int = posting.RATE_MAX_AGE_DAYS) -> Rate | None:
    """The last rate published on or before `on`, no older than max_age_days."""
    rows = db.execute("""
        SELECT rate_date, rate FROM master.fx_rate
        WHERE provider = :p AND base = :b AND quote = :q AND rate_date <= :on AND rate_date >= :oldest
        ORDER BY rate_date DESC LIMIT 1""",
        {"p": provider, "b": base, "q": quote, "on": on, "oldest": on - timedelta(days=max_age_days)})
    if not rows:
        return None
    rate = Decimal(str(rows[0]["rate"])).normalize()
    return Rate(date.fromisoformat(str(rows[0]["rate_date"])), base, quote, rate, provider)


def open_items(db: Executor, account: str, on: date) -> list[fx.OpenItem]:
    """What is owed on a revalued account at the end of `on`, per PO, in yuan and in dollars."""
    acct = ledger.ACCOUNTS[account]
    sign = 1 if acct.normal_side is ledger.Side.DEBIT else -1
    rows = db.execute("""
        SELECT l.po_number, l.supplier_code,
               sum(CASE l.side WHEN 'debit' THEN l.amount_minor ELSE -l.amount_minor END) AS foreign_net,
               sum(CASE l.side WHEN 'debit' THEN l.functional_minor ELSE -l.functional_minor END) AS usd_net
        FROM ledger.journal_line l JOIN ledger.journal_entry e ON e.id = l.entry_id
        WHERE l.account_code = :a AND e.entry_date <= :on
        GROUP BY l.po_number, l.supplier_code
        ORDER BY l.po_number NULLS FIRST, l.supplier_code""", {"a": account, "on": on})
    return [fx.OpenItem(account, r["po_number"], r["supplier_code"],
                        Money(sign * int(r["foreign_net"]), acct.currency),
                        Money(sign * int(r["usd_net"]), ledger.FUNCTIONAL)) for r in rows]


@dataclass(frozen=True)
class Revalued:
    account: str
    month_end: date
    rate: Rate
    entry_id: int | None        # None when nothing moved
    replayed: bool = False


def revalue(db: Executor, on: date, client: FrankfurterClient | None = None) -> list[Revalued]:
    """Revalue every revalued account at the month end `on`, once. Fetches the rate when it
    isn't stored yet and a client is given; otherwise raises NotReady."""
    if on != fx.month_end(on):
        raise ledger.Invalid(f"{on} is not a month end")
    out = []
    for account in sorted(a.code for a in ledger.CHART if a.revalue):
        currency = ledger.ACCOUNTS[account].currency
        rate = rate_on(db, currency, on)
        if rate is None and client is not None:
            store(db, [client.rate_on(on, quote=currency)])
            rate = rate_on(db, currency, on)
        if rate is None:
            raise posting.NotReady(f"no USD/{currency} rate on or before {on}")
        with db.transaction() as tx:
            tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": LOCK})
            entry = fx.revaluation(on, open_items(tx, account, on), rate.rate, rate.rate_date, currency)
            if entry is None:
                first = ledger_repo.find(tx, fx.revaluation_key(account, on))
                out.append(Revalued(account, on, rate, first, first is not None))
                continue
            posted = ledger_repo.post(tx, entry)
        out.append(Revalued(account, on, rate, posted.entry_id, posted.replayed))
    return out
