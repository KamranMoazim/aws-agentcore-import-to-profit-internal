"""Day 30: read what the evidence pack needs. Read-only: nothing here writes to any table.

It reads module 5's ops.decision_record as rows (not through module 5's own reader), so the chain
check in truemargin.evidence.chain does not depend on the code it is checking.
"""
from __future__ import annotations

import json
from datetime import date, datetime

from db import ledger_repo, stock_repo
from db.executor import Executor
from truemargin import ledger
from truemargin.evidence import close
from truemargin.evidence.pack import month_bounds
from truemargin.money import Money


def _j(v):
    return json.loads(v) if isinstance(v, str) else v


def _array(v) -> list[str]:
    if isinstance(v, list):
        return v
    if not v:
        return []
    return [x.strip('"') for x in str(v).strip("{}").split(",") if x]


def _d(v) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def decision_records(db: Executor) -> list[dict]:
    """Every record, id order, with the type of the exception it decides (the pack groups by it)."""
    out = []
    for r in db.execute("""
            SELECT d.id, d.exception_id, d.kind, d.actor, d.actor_kind, d.body, d.evidence, d.prev_hash, d.hash,
                   d.created_at, e.type AS exception_type
            FROM ops.decision_record d JOIN ops.exception e ON e.id = d.exception_id
            ORDER BY d.id""", {}):
        r = dict(r)
        r["body"] = _j(r["body"])
        r["evidence"] = _array(r["evidence"])
        r["prev_hash"], r["hash"] = r["prev_hash"].strip(), r["hash"].strip()
        out.append(r)
    return out


def payment_runs(db: Executor, month: str) -> dict:
    """Day 26: every run with something done in the month, its requests and the month's events."""
    start, end = month_bounds(month)
    p = {"s": start, "e": end}
    events = db.execute("""SELECT id, run_id, request_id, event, actor, detail, at FROM ops.payment_event
                           WHERE at >= :s AND at < :e ORDER BY id""", p)
    run_ids = sorted({int(x["run_id"]) for x in events})
    if not run_ids:
        return {"runs": [], "requests": [], "events": []}
    ids = ",".join(str(i) for i in run_ids)          # integers from the database, not input
    runs = db.execute(f"""SELECT id, run_ref, run_date, status, prepared_by, prepared_at, approved_by, approved_at,
                                cancelled_by, cancelled_at, cancel_reason, closed_at
                         FROM ops.payment_run WHERE id IN ({ids}) ORDER BY id""", {})
    reqs = db.execute(f"""SELECT r.id, r.run_id, r.item_key, r.source_ref, p.name AS payee, r.amount_minor, r.currency,
                                r.rail, r.status, r.due_date, r.mercury_status, r.released_at
                         FROM ops.payment_request r JOIN ops.payee p ON p.id = r.payee_id
                         WHERE r.run_id IN ({ids}) ORDER BY r.id""", {})
    for e in events:
        e["detail"] = _j(e["detail"])
    return {"runs": runs, "requests": reqs, "events": events}


def shipment_costs(db: Executor) -> list[dict]:
    """Day 28: the latest cost run, per shipment, in micro-dollars."""
    return db.execute("SELECT * FROM ops.shipment_cost_latest ORDER BY shipment_ref", {})


def entries(db: Executor, to: date) -> list[ledger.Entry]:
    ids = db.execute("SELECT id FROM ledger.journal_entry WHERE entry_date <= :to ORDER BY entry_date, id", {"to": to})
    return [ledger_repo.get(db, int(r["id"])) for r in ids]


def debit_notes(db: Executor, to: date) -> list[close.DebitNote]:
    """Day 13's notes as they stood at month end (a note applied after it is still open then)."""
    rows = db.execute("""SELECT note_number, supplier_code, shipment_ref, status, amount_usd_minor, decided_at, applied_at
                         FROM matching.debit_note WHERE issue_date <= :to ORDER BY note_number""", {"to": to})
    out = []
    for r in rows:
        status = r["status"]
        if status == "applied" and (_d(r["applied_at"]) or to) > to:
            status = "approved"
        if status in ("approved", "rejected") and (_d(r["decided_at"]) or to) > to:
            status = "pending_decision"
        out.append(close.DebitNote(r["note_number"], r["supplier_code"], r["shipment_ref"], status,
                                   Money(int(r["amount_usd_minor"]), "USD")))
    return out


def payments(db: Executor, to: date) -> list[close.Payment]:
    """Day 26's requests with their run's approval; released PO instalments post under the key the
    posting rules give them (event:<event_id>); a paid bill has no posting rule yet."""
    rows = db.execute("""
        SELECT r.run_ref, q.source_ref, p.name AS payee, q.amount_minor, q.currency, q.status,
               r.approved_at, q.released_at, q.idempotency_key
        FROM ops.payment_request q JOIN ops.payment_run r ON r.id = q.run_id JOIN ops.payee p ON p.id = q.payee_id
        WHERE r.approved_at IS NOT NULL AND r.approved_at::date <= :to ORDER BY q.id""", {"to": to})
    out = []
    for r in rows:
        bill = str(r["source_ref"]).startswith("BILL/")
        out.append(close.Payment(r["run_ref"], r["source_ref"], r["payee"], Money(int(r["amount_minor"]), r["currency"].strip()),
                                 r["status"], _d(r["approved_at"]), _d(r["released_at"]),
                                 None if bill else f"event:{r['idempotency_key']}"))
    return out


NOT_READ_YET = ("goods_in_transit", "accruals", "true_ups_and_margin")


def close_inputs(db: Executor, month_end: date, *, cny_per_usd, cny_rate_date: date, chain: dict) -> close.CloseInputs:
    """What the database holds for the close. Title dates (day 6), free time (day 9) and the margin
    report (day 19) are not read here yet, so those three items come back "not checked" and the
    month cannot show ready until a person checks them by hand."""
    snap = stock_repo.latest_snapshot(db, month_end) or stock_repo.latest_snapshot(db, month_end, before=True)
    levels = stock_repo._snapshot(db, int(snap["id"]))[1] if snap else []
    return close.CloseInputs(
        month_end=month_end, entries=entries(db, month_end), cny_per_usd=cny_per_usd, cny_rate_date=cny_rate_date,
        stock=levels, books=stock_repo.book_as_of(db, month_end), known_skus=stock_repo.known_skus(db),
        debit_notes=debit_notes(db, month_end), payments=payments(db, month_end), chain=chain,
        not_checked=NOT_READ_YET)
