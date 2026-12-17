"""Post business events to the ledger through the rules in truemargin.posting.

One posting at a time: each event takes a transaction-scoped advisory lock, reads the facts
it needs and posts in the same transaction. Two events about one shipment (a receipt and a
freight bill) can't both read the goods in transit before either has posted.

An event already posted is answered from its key before the rule runs again, because the
facts have moved on since (after the receipt, nothing is in transit, and the receipt rule
would wait forever).
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

from db import ledger_repo
from db.executor import DatabaseError, Executor
from truemargin import ledger, posting
from truemargin.money import Money

LOCK = "ledger.posting"


class LedgerFacts:
    def __init__(self, db: Executor):
        self.db = db

    def balance(self, account: str, **dims) -> Money:
        return ledger_repo.balance(self.db, account, **dims)

    def foreign(self, account: str, **dims) -> Money:
        acct = ledger.ACCOUNTS[account]
        net = sum((1 if ln.side is ledger.Side.DEBIT else -1) * ln.amount.minor
                  for ln in ledger_repo.lines(self.db, account=account, **dims))
        return Money(net if acct.normal_side is ledger.Side.DEBIT else -net, acct.currency)

    def rate(self, currency: str, on: date) -> Decimal | None:
        from db import fx_repo                       # fx_repo shares this module's lock
        r = fx_repo.rate_on(self.db, currency, on)
        return r.rate if r else None

    def posted(self, event_type: str, ref: str) -> bool:
        return bool(self.db.execute("""
            SELECT 1 AS posted FROM ledger.journal_entry WHERE source = :t AND source_ref = :r""",
            {"t": event_type, "r": ref}))


def post_event(db: Executor, event: posting.Event) -> ledger_repo.Posted:
    """Post the event's entry once. Raises NotReady (try later) or a permanent error."""
    try:
        with db.transaction() as tx:
            tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": LOCK})
            first = tx.execute("SELECT id, event_hash FROM ledger.journal_entry WHERE idempotency_key = :k",
                               {"k": event.key})
            if first:
                if first[0]["event_hash"] != event.content_hash():
                    raise posting.EventReused(f"event {event.id} was posted as entry #{first[0]['id']} "
                                              f"with other content")
                return ledger_repo.Posted(int(first[0]["id"]), True)
            return ledger_repo.post(tx, posting.entry_for(event, LedgerFacts(tx)))
    except DatabaseError as e:
        raise ledger_repo.Refused(str(e)) from e


def raise_exception(db: Executor, event: posting.Event, reason: str) -> None:
    """An event that can never post goes to a person, once per event."""
    d = event.detail
    db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, supplier_code,
                                   po_number, shipment_ref, evidence, raised_by)
        VALUES (:k, 'posting_refused', 'ledger', 'open', 'controller', :title, :sup, :po, :shp,
                CAST(:ev AS jsonb), 'posting')
        ON CONFLICT (exception_key) DO NOTHING""",
        {"k": f"posting:{event.id}", "title": f"{event.type} could not be posted: {reason}"[:300],
         "sup": d.get("supplier_code"), "po": d.get("po_number"), "shp": d.get("shipment_ref"),
         "ev": json.dumps({"event_id": event.id, "detail_type": event.type, "detail": d, "reason": reason})})
