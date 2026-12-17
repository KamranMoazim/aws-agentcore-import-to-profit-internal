"""The daily journal to QuickBooks Online, through integration.outbox (day 20).

Two steps, each safe to run again at any time:

    build(db, through)   claims every ledger entry dated on or before `through` that no summary
                         has yet, and writes one outbox row per day: the journal, its DocNumber
                         and the requestid every retry will reuse. Same transaction, posting lock.
    send(db, qbo)        works through the rows not yet in QuickBooks. A row whose last call timed
                         out is looked up by DocNumber before anything is sent again.

No database transaction is open while QuickBooks is being called. The row's state moves only
after QuickBooks has answered, and every call leaves an attempt row.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date

from db.executor import Executor
from db.posting_repo import LOCK
from integrations.quickbooks.client import QuickBooks, Reconnect, Rejected, Throttled, Unknown
from truemargin import books_sync
from truemargin.books_sync import AccountMap, Journal, LedgerLine, NotMapped
from truemargin.exceptions import taxonomy

# Day 21's taxonomy names this type for day 20: owner, stage and SLA come from there.
EXCEPTION_TYPE = "sync_unconfirmed"

PENDING, UNKNOWN, SENT, HELD, FAILED = "pending", "unknown", "sent", "held", "failed"


@dataclass
class Built:
    written: list[str] = field(default_factory=list)       # doc numbers
    netted_to_zero: list[str] = field(default_factory=list)  # dates with nothing to send
    blocked: list[str] = field(default_factory=list)        # dates waiting on a mapping
    before_start: list[int] = field(default_factory=list)   # late entries dated before go-live
    not_started: bool = False


@dataclass
class Sent:
    created: list[str] = field(default_factory=list)
    found: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    stopped: str = ""                                       # why the run stopped early, if it did

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v}


def _d(v) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def accounts(db: Executor) -> dict[str, AccountMap]:
    return {r["account_code"]: AccountMap(r["account_code"], r["qbo_account_id"], r["qbo_name"], bool(r["needs_vendor"]))
            for r in db.execute("SELECT * FROM integration.qbo_account_map")}


def vendors(db: Executor) -> dict[str, str]:
    return {r["supplier_code"]: r["qbo_vendor_id"] for r in db.execute("SELECT * FROM integration.qbo_vendor_map")}


T = taxonomy.get(EXCEPTION_TYPE)


def raise_exception(db: Executor, key: str, title: str, evidence: dict, amount_minor: int | None = None) -> None:
    db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, amount_minor, currency,
                                   evidence, raised_by)
        VALUES (:k, :type, :stage, 'open', :owner, :title, :amt,
                CASE WHEN CAST(:amt AS bigint) IS NULL THEN NULL ELSE 'USD' END, CAST(:ev AS jsonb), 'qbo-sync')
        ON CONFLICT (exception_key) DO NOTHING""",
        {"k": key, "type": T.code, "stage": T.stage, "owner": T.owner, "title": title[:300], "amt": amount_minor, "ev": json.dumps(evidence, default=str)})


# ---------------------------------------------------------------- build

def start(db: Executor, sync_from: date, set_by: str) -> bool:
    """Go live: QuickBooks holds everything dated before `sync_from`. Set once."""
    return bool(db.execute("""INSERT INTO integration.qbo_setting (sync_from, set_by) VALUES (:d, :by)
                              ON CONFLICT DO NOTHING RETURNING sync_from""", {"d": sync_from, "by": set_by}))


def build(db: Executor, through: date) -> Built:
    out = Built()
    with db.transaction() as tx:
        tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": LOCK})
        setting = tx.execute("SELECT sync_from, set_at FROM integration.qbo_setting")
        if not setting:
            out.not_started = True
            return out
        sync_from = _d(setting[0]["sync_from"])
        # Posted after go-live but dated before it: QuickBooks never sees it unless a person enters it.
        for r in tx.execute("""
                SELECT e.id, e.entry_date, e.description FROM ledger.journal_entry e
                 WHERE e.entry_date < :f AND e.posted_at > CAST(:at AS timestamptz)
                   AND NOT EXISTS (SELECT 1 FROM integration.synced_entry s WHERE s.entry_id = e.id)
                 ORDER BY e.id""", {"f": sync_from, "at": str(setting[0]["set_at"])}):
            raise_exception(tx, f"qbo:before_start:{r['id']}",
                            f"Entry {r['id']} is dated {_d(r['entry_date'])}, before QuickBooks sync started on "
                            f"{sync_from}: enter it in QuickBooks by hand", {"entry_id": r["id"],
                                                                             "description": r["description"]})
            tx.execute("INSERT INTO integration.synced_entry (entry_id, skipped) VALUES (:e, 'before_sync_start')",
                       {"e": r["id"]})
            out.before_start.append(int(r["id"]))
        rows = tx.execute("""
            SELECT e.id AS entry_id, e.entry_date, l.account_code, l.side, l.functional_minor, l.supplier_code
              FROM ledger.journal_entry e JOIN ledger.journal_line l ON l.entry_id = e.id
             WHERE e.entry_date BETWEEN :f AND :through
               AND NOT EXISTS (SELECT 1 FROM integration.synced_entry s WHERE s.entry_id = e.id)
             ORDER BY e.entry_date, e.id, l.line_no""", {"f": sync_from, "through": through})
        if not rows:
            return out
        amap, vmap = accounts(tx), vendors(tx)
        by_day: dict[date, list[LedgerLine]] = {}
        for r in rows:
            ln = LedgerLine(int(r["entry_id"]), _d(r["entry_date"]), r["account_code"], r["side"],
                            int(r["functional_minor"]), r["supplier_code"])
            by_day.setdefault(ln.entry_date, []).append(ln)
        for day in sorted(by_day):
            lines = by_day[day]
            seq = int(tx.execute("SELECT COALESCE(max(seq), 0) + 1 AS n FROM integration.outbox WHERE txn_date = :d",
                                 {"d": day})[0]["n"])
            try:
                j = books_sync.summarize(lines, day, seq, amap, vmap)
            except NotMapped as e:
                out.blocked.append(day.isoformat())
                raise_exception(tx, f"qbo:unmapped:{e.what}:{','.join(e.codes)}",
                                f"QuickBooks has no {e.what} for {', '.join(e.codes)}: {day} is not sent until it does",
                                {"what": e.what, "codes": e.codes, "first_day": day})
                continue
            entry_ids = sorted({ln.entry_id for ln in lines})
            outbox_id = None
            if j is None:
                out.netted_to_zero.append(day.isoformat())
            else:
                payload = j.payload()
                phash = books_sync.payload_hash(payload)
                rid = books_sync.request_id(j.doc_number, phash)
                outbox_id = tx.execute("""
                    INSERT INTO integration.outbox (txn_date, seq, doc_number, request_id, payload, payload_hash,
                                                    total_minor)
                    VALUES (:d, :seq, :doc, :rid, CAST(:p AS jsonb), :h, :t) RETURNING id""",
                    {"d": day, "seq": seq, "doc": j.doc_number, "rid": rid, "p": json.dumps(payload), "h": phash,
                     "t": j.total_minor})[0]["id"]
                out.written.append(j.doc_number)
            for eid in entry_ids:
                tx.execute("INSERT INTO integration.synced_entry (entry_id, outbox_id, skipped) VALUES (:e, :o, :s)",
                           {"e": eid, "o": outbox_id, "s": None if outbox_id else "netted_to_zero"})
    return out


# ---------------------------------------------------------------- send

def _attempt(db: Executor, row: dict, call: str, outcome: str, external_id: str | None = None,
             detail: str = "") -> None:
    db.execute("""
        INSERT INTO integration.sync_attempt (outbox_id, call, outcome, request_id, external_id, detail)
        VALUES (:o, :c, :out, :rid, :x, :d)""",
        {"o": row["id"], "c": call, "out": outcome, "rid": row["request_id"], "x": external_id, "d": detail[:500]})


def _move(db: Executor, row: dict, state: str) -> None:
    db.execute("UPDATE integration.outbox SET state = :s WHERE id = :id AND state IN ('pending', 'unknown')",
               {"s": state, "id": row["id"]})


def _sent(db: Executor, row: dict, je: dict, call: str, outcome: str) -> None:
    with db.transaction() as tx:
        n = tx.execute("""
            UPDATE integration.outbox SET state = 'sent', external_id = :x, sync_token = :t, sent_at = now()
             WHERE id = :id AND state IN ('pending', 'unknown') RETURNING id""",
            {"x": str(je["Id"]), "t": str(je.get("SyncToken", "")), "id": row["id"]})
        if n:
            _attempt(tx, row, call, outcome, str(je["Id"]))
            tx.execute("""
                INSERT INTO integration.external_ref (system, kind, local_key, external_id)
                VALUES ('quickbooks', 'journal', :doc, :x) ON CONFLICT DO NOTHING""",
                {"doc": row["doc_number"], "x": str(je["Id"])})


def _hold(db: Executor, row: dict, call: str, outcome: str, title: str, evidence: dict) -> None:
    with db.transaction() as tx:
        _move(tx, row, HELD)
        _attempt(tx, row, call, outcome, detail=title)
        raise_exception(tx, f"qbo:{outcome}:{row['doc_number']}", title,
                        {"doc_number": row["doc_number"], "txn_date": row["txn_date"], **evidence}, int(row["total_minor"]))


def send(db: Executor, qbo: QuickBooks) -> Sent:
    out = Sent()
    rows = db.execute("""SELECT * FROM integration.outbox WHERE state IN ('pending', 'unknown')
                         ORDER BY txn_date, seq""")
    close: list[date | None] = []          # read once per run, only if something is about to be created
    for row in rows:
        doc, rid = row["doc_number"], row["request_id"]
        j = Journal.from_payload(row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"]))
        call = "lookup" if row["state"] == UNKNOWN else "create"
        try:
            if row["state"] == UNKNOWN:
                found = books_sync.judge(qbo.find_journals(doc), j, rid)
                if found.one:
                    _sent(db, row, found.one, "lookup", "found")
                    out.found.append(doc)
                    continue
                if found.ours or found.others:
                    _hold(db, row, "lookup", "not_ours",
                          f"QuickBooks has {len(found.ours) + len(found.others)} journal(s) numbered {doc} that "
                          f"don't match what TrueMargin sent: check before anything is sent again",
                          {"ids": [je.get("Id") for je in found.ours + found.others]})
                    out.held.append(doc)
                    continue
                _attempt(db, row, "lookup", "not_found")
                call = "create"
            if not close:
                call = "close_date"
                close.append(qbo.book_close_date())
                call = "create"
            if close[0] and j.txn_date <= close[0]:
                _hold(db, row, "close_date", "period_closed",
                      f"{doc} is dated {j.txn_date}, inside QuickBooks' closed books (closing date {close[0]})",
                      {"close_date": close[0]})
                out.held.append(doc)
                continue
            je = qbo.create_journal(books_sync.body(j, rid), rid)
            _sent(db, row, je, "create", "created")
            out.created.append(doc)
        except Unknown as e:
            with db.transaction() as tx:
                if call == "create":
                    _move(tx, row, UNKNOWN)
                _attempt(tx, row, call, "timed_out", detail=str(e))
            out.unknown.append(doc)
            out.stopped = f"QuickBooks did not answer for {doc}; looked up on the next run"
            break
        except Throttled as e:
            _attempt(db, row, call, "throttled", detail=str(e))
            out.stopped = "QuickBooks is throttling; the rest waits for the next run"
            break
        except Rejected as e:
            with db.transaction() as tx:
                tx.execute("UPDATE integration.outbox SET state = 'failed' WHERE id = :id AND state IN "
                           "('pending', 'unknown')", {"id": row["id"]})
                _attempt(tx, row, call, "rejected", detail=f"{e.fault_type} {e.code}: {e.message}")
                raise_exception(tx, f"qbo:rejected:{doc}", f"QuickBooks rejected {doc}: {e.message or e.code}",
                                {"doc_number": doc, "status": e.status, "fault": e.fault_type, "code": e.code},
                                int(row["total_minor"]))
            out.failed.append(doc)
        except Reconnect as e:
            with db.transaction() as tx:
                _attempt(tx, row, call, "reconnect", detail=str(e))
                raise_exception(tx, "qbo:reconnect", "QuickBooks needs to be connected again before journals can go",
                                {"first_waiting": doc})
            out.stopped = "QuickBooks needs to be connected again"
            break
    return out


def release(db: Executor, doc_number: str) -> bool:
    """A person cleared a held journal (reopened the period, removed a look-alike): send it again,
    with the same requestid. Only held rows move."""
    return bool(db.execute("UPDATE integration.outbox SET state = 'pending' WHERE doc_number = :d AND state = 'held' "
                           "RETURNING id", {"d": doc_number}))


def outbox(db: Executor) -> list[dict]:
    return db.execute("""SELECT id, txn_date, seq, doc_number, request_id, total_minor, state, external_id, sent_at
                           FROM integration.outbox ORDER BY txn_date, seq""")


def attempts(db: Executor, doc_number: str) -> list[dict]:
    return db.execute("""SELECT a.call, a.outcome, a.request_id, a.external_id, a.detail
                           FROM integration.sync_attempt a JOIN integration.outbox o ON o.id = a.outbox_id
                          WHERE o.doc_number = :d ORDER BY a.id""", {"d": doc_number})
