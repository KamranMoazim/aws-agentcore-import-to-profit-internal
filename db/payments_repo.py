"""Payment runs in Aurora (schema ops). Every function runs as the tm_payments database role.

The domain rules live in truemargin.payments; this module reads what they need and writes what
they decided. The database checks the parts that must hold whatever the code does: dual
control, holds, one live request per payable, immutable amounts (V015__payments.sql).
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from db import purchasing_repo
from db.executor import DatabaseError, Executor
from truemargin.money import Money
from truemargin.payments import controls, ledger_events, runs
from truemargin.payments.model import Payable, PayeeAccount, PaymentRun, Rail

LIVE = ("prepared", "approved", "submitted", "instruction_ready", "cancel_requested", "released")


class NotFound(LookupError):
    pass


class Conflict(Exception):
    pass


def who(principal: str) -> str:
    """The identity stored for a person: their IAM role or user, not the session."""
    return controls.role_name(principal)


def _j(v: Any) -> Any:
    """jsonb comes back as text through the Data API and as objects through psycopg."""
    return json.loads(v) if isinstance(v, str) else v


def _dt(v: Any) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace(" ", "T").replace("Z", "+00:00"))


def _event(db: Executor, run_id: int, event: str, actor: str, request_id: int | None = None,
           detail: dict | None = None) -> None:
    db.execute("""INSERT INTO ops.payment_event (run_id, request_id, event, actor, detail)
                  VALUES (:r, :q, :e, :a, CAST(:d AS jsonb))""",
               {"r": run_id, "q": request_id, "e": event, "a": actor, "d": json.dumps(detail or {})})


# ---- payees and bank details ------------------------------------------------------------------

def upsert_payee(db: Executor, code: str, name: str, kind: str, country: str,
                 supplier_code: str | None = None) -> int:
    rows = db.execute("""
        INSERT INTO ops.payee (code, name, kind, country, supplier_id)
        VALUES (:c, :n, :k, :co, (SELECT id FROM master.supplier WHERE code = :s))
        ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name
        RETURNING id""", {"c": code, "n": name, "k": kind, "co": country, "s": supplier_code})
    return rows[0]["id"]


def add_account(db: Executor, acct: PayeeAccount, callback_note: str = "") -> int:
    """A new version of a payee's bank details. It starts unverified, whatever the source."""
    controls.require_person(acct.entered_by)
    with db.transaction() as tx:
        head = tx.execute("SELECT id FROM ops.payee WHERE code = :c FOR UPDATE", {"c": acct.payee_code})
        if not head:
            raise NotFound(acct.payee_code)
        nxt = tx.execute("SELECT COALESCE(max(version), 0) + 1 AS v FROM ops.payee_account WHERE payee_id = :p",
                         {"p": head[0]["id"]})[0]["v"]
        if acct.version != nxt:
            raise Conflict(f"{acct.payee_code}: next bank details version is {nxt}, not {acct.version}")
        return tx.execute("""
            INSERT INTO ops.payee_account (payee_id, version, rail, currency, bank_name, swift, account_last4,
                routing_last4, mercury_recipient_id, source, entered_by, entered_at, callback_note)
            VALUES (:p, :v, :rail, :cur, :bank, :swift, :l4, :r4, :rid, :src, :by, :at, :note)
            RETURNING id""",
            {"p": head[0]["id"], "v": acct.version, "rail": acct.rail.value, "cur": acct.currency,
             "bank": acct.bank_name, "swift": acct.swift, "l4": acct.account_last4, "r4": acct.routing_last4,
             "rid": acct.mercury_recipient_id, "src": acct.source, "by": who(acct.entered_by),
             "at": acct.entered_at, "note": callback_note})[0]["id"]


def _decide_account(db: Executor, payee_code: str, version: int, actor: str, note: str, verdict: str) -> None:
    rows = db.execute("""
        SELECT a.id, a.entered_by, a.verified_by, a.rejected_by FROM ops.payee_account a
        JOIN ops.payee p ON p.id = a.payee_id WHERE p.code = :c AND a.version = :v""",
                      {"c": payee_code, "v": version})
    if not rows:
        raise NotFound(f"{payee_code} version {version}")
    controls.check_verifier(rows[0]["entered_by"], actor)
    col = "verified" if verdict == "verified" else "rejected"
    db.execute(f"""UPDATE ops.payee_account SET {col}_by = :by, {col}_at = now(),
                   callback_note = callback_note || CASE WHEN callback_note = '' THEN '' ELSE ' | ' END || :n
                   WHERE id = :id""", {"by": who(actor), "n": note, "id": rows[0]["id"]})


def verify_account(db: Executor, payee_code: str, version: int, verifier: str, note: str) -> None:
    """The controller called a number they already had (never one from the email) and the
    payee confirmed the new details."""
    _decide_account(db, payee_code, version, verifier, note, "verified")


def reject_account(db: Executor, payee_code: str, version: int, actor: str, note: str) -> None:
    _decide_account(db, payee_code, version, actor, note, "rejected")


def current_accounts(db: Executor) -> dict[str, PayeeAccount]:
    """The newest version per payee that nobody rejected (verified or not: the run shows it)."""
    rows = db.execute("""
        SELECT DISTINCT ON (p.code) p.code, a.* FROM ops.payee_account a JOIN ops.payee p ON p.id = a.payee_id
        WHERE a.rejected_by IS NULL ORDER BY p.code, a.version DESC""")
    return {r["code"]: PayeeAccount(
        payee_code=r["code"], version=r["version"], rail=Rail(r["rail"]), currency=r["currency"].strip(),
        account_last4=r["account_last4"], entered_by=r["entered_by"], entered_at=_dt(r["entered_at"]),
        source=r["source"], bank_name=r["bank_name"], swift=r["swift"], routing_last4=r["routing_last4"],
        mercury_recipient_id=r["mercury_recipient_id"], verified_by=r["verified_by"],
        verified_at=_dt(r["verified_at"])) for r in rows}


def payee_names(db: Executor) -> dict[str, str]:
    return {r["code"]: r["name"] for r in db.execute("SELECT code, name FROM ops.payee")}


# ---- what is owed -------------------------------------------------------------------------------

def po_payables(db: Executor, evidence: dict[str, dict]) -> list[Payable]:
    """PO instalments for the POs named in evidence: {"PO-1042": {"bl_copy_received": "2026-10-30",
    "invoice_number": "LY-CI-260918"}}. Until day 8 stores bills of lading, the B/L copy date is
    passed in by the person preparing the run."""
    out: list[Payable] = []
    for number, ev in sorted(evidence.items()):
        po = purchasing_repo.get(db, number)
        payee = db.execute("""SELECT p.code FROM ops.payee p JOIN master.supplier s ON s.id = p.supplier_id
                              WHERE s.code = :s""", {"s": po.supplier_code})
        if not payee:
            raise NotFound(f"no payee for supplier {po.supplier_code}")
        bl = ev.get("bl_copy_received")
        out += runs.payables_from_po(po, payee[0]["code"], bl_copy_received=date.fromisoformat(bl) if bl else None,
                                     invoice_number=ev.get("invoice_number"))
    return out


def open_discrepancies(db: Executor, po_numbers: list[str]) -> dict[str, list[tuple[str, str]]]:
    """Day 3's cross checks that are still errors, per PO."""
    out: dict[str, list[tuple[str, str]]] = {}
    for number in po_numbers:
        rows = db.execute("""SELECT code, message FROM docs.cross_check
                             WHERE scope = 'po' AND scope_ref = :p AND severity = 'error' ORDER BY id""",
                          {"p": number})
        if rows:
            out[number] = [(r["code"], r["message"]) for r in rows]
    return out


def bank_change_open(db: Executor) -> set[str]:
    """Day 25: payees whose supplier has a vendor_bank_change exception still open (from an email the
    screen flagged, or an invoice whose bank details differ). The payments role reads three columns of
    ops.exception for this and nothing else (V021)."""
    rows = db.execute("""SELECT DISTINCT p.code FROM ops.payee p JOIN master.supplier s ON s.id = p.supplier_id
                         JOIN ops.exception e ON e.supplier_code = s.code
                         WHERE e.type = 'vendor_bank_change' AND e.status NOT IN ('resolved', 'dismissed')""")
    return {r["code"] for r in rows}


def in_flight(db: Executor) -> set[str]:
    rows = db.execute("SELECT source_ref FROM ops.payment_request WHERE status IN ('prepared', 'approved', "
                      "'submitted', 'instruction_ready', 'cancel_requested', 'released')")
    return {r["source_ref"] for r in rows}


# ---- runs --------------------------------------------------------------------------------------

def save_run(db: Executor, run: PaymentRun, preparer: str) -> int:
    controls.require_person(preparer)
    try:
        with db.transaction() as tx:
            run_id = tx.execute("""INSERT INTO ops.payment_run (run_ref, run_date, prepared_by, skipped)
                                   VALUES (:r, :d, :by, CAST(:s AS jsonb)) RETURNING id""",
                                {"r": run.run_ref, "d": run.run_date, "by": who(preparer),
                                 "s": json.dumps([{"source_ref": s.source_ref, "reason": s.reason}
                                                  for s in run.skipped])})[0]["id"]
            for i in run.items:
                acct = None
                if i.account_version is not None:
                    acct = tx.execute("""SELECT a.id FROM ops.payee_account a JOIN ops.payee p ON p.id = a.payee_id
                                         WHERE p.code = :c AND a.version = :v""",
                                      {"c": i.payee_code, "v": i.account_version})[0]["id"]
                tx.execute("""
                    INSERT INTO ops.payment_request (run_id, item_key, source_kind, source_ref, payee_id,
                        payee_account_id, rail, amount_minor, currency, due_date, memo, idempotency_key, status,
                        holds, warnings)
                    VALUES (:run, :k, :sk, :k, (SELECT id FROM ops.payee WHERE code = :payee), :acct, :rail, :amt,
                            :cur, :due, :memo, :idem, :st, CAST(:holds AS jsonb), CAST(:warn AS jsonb))""",
                           {"run": run_id, "k": i.item_key, "sk": i.source_kind.value, "payee": i.payee_code,
                            "acct": acct, "rail": i.rail.value if i.rail else None, "amt": i.amount.minor,
                            "cur": i.amount.currency, "due": i.due_date, "memo": i.memo,
                            "idem": i.idempotency_key, "st": "prepared" if i.ready else "held",
                            "holds": json.dumps([{"code": h.code, "message": h.message} for h in i.holds]),
                            "warn": json.dumps(list(i.warnings))})
            _event(tx, run_id, "prepared", who(preparer), detail={
                "principal": preparer, "ready": len(run.ready), "held": len(run.held),
                "totals": {c: str(m.as_decimal()) for c, m in run.totals().items()}})
            return run_id
    except DatabaseError as e:
        if e.kind == "unique":
            raise Conflict(f"{run.run_ref}: the run or one of its items already exists ({e})") from e
        raise


def _run(db: Executor, run_ref: str, lock: bool = False) -> dict:
    rows = db.execute("SELECT * FROM ops.payment_run WHERE run_ref = :r" + (" FOR UPDATE" if lock else ""),
                      {"r": run_ref})
    if not rows:
        raise NotFound(run_ref)
    return rows[0]


def requests(db: Executor, run_id: int, statuses: tuple[str, ...] | None = None, lock: bool = False) -> list[dict]:
    # ledger_code: the payee's supplier code in the books (its master.supplier, else the vendor the
    # QuickBooks sync maps by name, as day 9 names the forwarder), so a paid bill clears the payable
    # that Freight Billed or Entry Summary Filed booked under that code.
    sql = """SELECT q.*, p.code AS payee_code, p.name AS payee_name, a.version AS account_version,
                    a.mercury_recipient_id, a.account_last4, a.routing_last4,
                    COALESCE(sup.code, (SELECT vm.supplier_code FROM integration.qbo_vendor_map vm
                                        WHERE lower(vm.qbo_name) = lower(p.name)
                                        ORDER BY vm.supplier_code LIMIT 1), p.code) AS ledger_code
             FROM ops.payment_request q JOIN ops.payee p ON p.id = q.payee_id
             LEFT JOIN master.supplier sup ON sup.id = p.supplier_id
             LEFT JOIN ops.payee_account a ON a.id = q.payee_account_id
             WHERE q.run_id = :r"""
    params: dict[str, Any] = {"r": run_id}
    if statuses:
        sql += " AND q.status IN (" + ", ".join(f":s{n}" for n in range(len(statuses))) + ")"
        params.update({f"s{n}": s for n, s in enumerate(statuses)})
    sql += " ORDER BY q.id" + (" FOR UPDATE OF q" if lock else "")
    out = []
    for r in db.execute(sql, params):
        r = dict(r)
        for k in ("holds", "warnings", "flags"):
            r[k] = _j(r[k])
        r["currency"] = r["currency"].strip()
        r["amount_minor"] = int(r["amount_minor"])
        out.append(r)
    return out


def get_run(db: Executor, run_ref: str) -> dict:
    run = dict(_run(db, run_ref))
    run["skipped"] = _j(run["skipped"])
    run["requests"] = requests(db, run["id"])
    run["events"] = [dict(e, detail=_j(e["detail"])) for e in db.execute(
        "SELECT event, actor, request_id, detail, at FROM ops.payment_event WHERE run_id = :r ORDER BY id",
        {"r": run["id"]})]
    return run


def approve_run(db: Executor, run_ref: str, approver: str) -> dict:
    """The AP clerk approves in TrueMargin. Only ready items are approved; held ones stay held."""
    with db.transaction() as tx:
        run = _run(tx, run_ref, lock=True)
        if run["status"] != "prepared":
            raise Conflict(f"{run_ref} is {run['status']}, not prepared")
        controls.check_approver(run["prepared_by"], approver)
        ready = requests(tx, run["id"], ("prepared",), lock=True)
        if not ready:
            raise Conflict(f"{run_ref} has nothing ready to approve")
        tx.execute("UPDATE ops.payment_run SET status = 'approved', approved_by = :by, approved_at = now() "
                   "WHERE id = :id", {"by": who(approver), "id": run["id"]})
        tx.execute("UPDATE ops.payment_request SET status = 'approved' WHERE run_id = :id AND status = 'prepared'",
                   {"id": run["id"]})
        _event(tx, run["id"], "approved", who(approver), detail={"principal": approver, "items": len(ready)})
    return get_run(db, run_ref)


def cancel_run(db: Executor, run_ref: str, actor: str, reason: str) -> dict:
    """Cancel what can still be cancelled here; ask the bank side to reject what is queued there;
    say plainly what is too late."""
    controls.require_person(actor)
    out: dict[str, list[str]] = {"cancelled": [], "reject_in_bank": [], "too_late": [], "unchanged": []}
    with db.transaction() as tx:
        run = _run(tx, run_ref, lock=True)
        if run["status"] in ("closed", "cancelled"):
            raise Conflict(f"{run_ref} is already {run['status']}")
        for q in requests(tx, run["id"], lock=True):
            action = controls.cancel_action(q["status"])
            if action == "cancel_here" or (q["status"] == "held"):
                tx.execute("UPDATE ops.payment_request SET status = 'cancelled' WHERE id = :id", {"id": q["id"]})
                out["cancelled"].append(q["item_key"])
            elif action == "reject_in_bank":
                if q["status"] == "submitted":
                    tx.execute("UPDATE ops.payment_request SET status = 'cancel_requested' WHERE id = :id",
                               {"id": q["id"]})
                out["reject_in_bank"].append(q["item_key"])
            elif action == "too_late":
                out["too_late"].append(q["item_key"])
            else:
                out["unchanged"].append(q["item_key"])
        if out["reject_in_bank"]:
            new = "cancel_requested"           # the controller rejects in the bank; the check step sees it
        elif run["status"] in ("prepared", "approved"):
            new = "cancelled"                  # nothing ever left TrueMargin
        else:
            new = "closed"                     # whatever went is gone; the rest is cancelled
        if new != run["status"]:
            tx.execute("UPDATE ops.payment_run SET status = :s, cancelled_by = :by, cancelled_at = now(), "
                       "cancel_reason = :why, closed_at = CASE WHEN :s = 'closed' THEN now() END WHERE id = :id",
                       {"s": new, "by": who(actor), "why": reason, "id": run["id"]})
        _event(tx, run["id"], "cancel", who(actor), detail={"principal": actor, "reason": reason, **out,
                                                             "recovery": list(controls.RECOVERY_STEPS)
                                                             if out["too_late"] else []})
    return {"run_ref": run_ref, "status": new, **out}


# ---- the bank side (called by the payment Lambda only) --------------------------------------------

def claim_for_submit(db: Executor, run_ref: str) -> tuple[dict, list[dict]]:
    """Lock the run and its approved requests. A cancelled run yields nothing to submit."""
    run = _run(db, run_ref, lock=True)
    if run["status"] not in ("approved", "submitted"):
        return dict(run), []
    return dict(run), requests(db, run["id"], ("approved",), lock=True)


def mark_run_submitted(db: Executor, run_id: int) -> None:
    db.execute("UPDATE ops.payment_run SET status = 'submitted' WHERE id = :id AND status = 'approved'", {"id": run_id})


def mark_submitted(db: Executor, q: dict, resp: dict, how: str, problems: list[str] | None = None) -> None:
    """problems: what the bank recorded that differs from what was approved (controls.reconcile)."""
    db.execute("""UPDATE ops.payment_request SET status = 'submitted', mercury_request_id = :mid,
                  mercury_status = :ms, flags = flags || CAST(:f AS jsonb) WHERE id = :id AND status = 'approved'""",
               {"mid": resp["requestId"], "ms": resp["status"], "f": json.dumps(problems or []), "id": q["id"]})
    _event(db, q["run_id"], "submitted", "payment-lambda", q["id"],
           {"mercury_request_id": resp["requestId"], "status": resp["status"], "how": how,
            "idempotency_key": q["idempotency_key"], "problems": problems or []})


def mark_instruction_ready(db: Executor, q: dict, instruction: dict) -> None:
    db.execute("UPDATE ops.payment_request SET status = 'instruction_ready' WHERE id = :id AND status = 'approved'",
               {"id": q["id"]})
    _event(db, q["run_id"], "instruction_ready", "payment-lambda", q["id"], instruction)


def mark_blocked(db: Executor, q: dict, problems: list[str]) -> None:
    db.execute("""UPDATE ops.payment_request SET status = 'blocked', flags = flags || CAST(:f AS jsonb)
                  WHERE id = :id AND status = 'approved'""", {"f": json.dumps(problems), "id": q["id"]})
    _event(db, q["run_id"], "blocked", "payment-lambda", q["id"], {"problems": problems})


def record_bank_status(db: Executor, q: dict, resp: dict, problems: list[str]) -> str | None:
    """Store what the bank says. Returns the new status if it changed."""
    new = controls.status_from_mercury(resp["status"])
    old = q["status"]
    if old == "cancel_requested" and new == "submitted":
        new = old                                     # still waiting for the controller to reject
    flags = list(problems)
    if old == "cancel_requested" and new == "released":
        flags.append("released after cancel was requested: recover it as a second transaction")
    if new == old:
        db.execute("UPDATE ops.payment_request SET mercury_status = :ms WHERE id = :id",
                   {"ms": resp["status"], "id": q["id"]})
        return None
    db.execute("""UPDATE ops.payment_request SET status = :s, mercury_status = :ms,
                  released_at = CASE WHEN :s = 'released' THEN now() ELSE NULL END,
                  flags = flags || CAST(:f AS jsonb) WHERE id = :id""",
               {"s": new, "ms": resp["status"], "f": json.dumps(flags), "id": q["id"]})
    _event(db, q["run_id"], new, "bank", q["id"],
           {"mercury_request_id": resp.get("requestId"), "status": resp["status"],
            "reviews": resp.get("reviews", []), "problems": flags, "idempotency_key": q["idempotency_key"]})
    return new


def mark_wire_sent(db: Executor, request_id: int, actor: str, bank_reference: str,
                   usd_debited: str | None = None) -> dict:
    """A person keyed the wire at the bank and gives the bank's reference, and for a foreign-currency
    wire the dollars the bank debited (the ledger books cash at that, day 17)."""
    controls.require_person(actor)
    with db.transaction() as tx:
        rows = tx.execute("SELECT * FROM ops.payment_request WHERE id = :id FOR UPDATE", {"id": request_id})
        if not rows:
            raise NotFound(str(request_id))
        q = rows[0]
        if q["status"] != "instruction_ready":
            raise Conflict(f"{q['item_key']} is {q['status']}, not a wire waiting to be sent")
        if not bank_reference.strip():
            raise Conflict("the bank's reference for the wire is required")
        usd_minor = None
        if q["currency"] != "USD":
            if not usd_debited:
                raise Conflict(f"{q['item_key']}: give the USD the bank debited for this {q['currency']} wire")
            try:
                usd_minor = Money.of(str(usd_debited), "USD").minor
            except (ValueError, ArithmeticError) as e:
                raise Conflict(f"usd_debited: {e}") from None
            if usd_minor <= 0:
                raise Conflict("usd_debited must be more than zero")
        tx.execute("""UPDATE ops.payment_request SET status = 'released', released_at = now(), bank_reference = :b,
                             usd_debited_minor = :u WHERE id = :id""",
                   {"b": bank_reference.strip(), "u": usd_minor, "id": request_id})
        _event(tx, q["run_id"], "released", who(actor), request_id,
               {"principal": actor, "bank_reference": bank_reference.strip(),
                "idempotency_key": q["idempotency_key"]})
        return {"item_key": q["item_key"], "status": "released"}


def close_if_done(db: Executor, run_id: int) -> bool:
    open_ = db.execute("""SELECT count(*) AS n FROM ops.payment_request WHERE run_id = :r
                          AND status IN ('approved', 'submitted', 'instruction_ready', 'cancel_requested')""",
                       {"r": run_id})[0]["n"]
    if int(open_):
        return False
    db.execute("""UPDATE ops.payment_run SET status = 'closed', closed_at = now()
                  WHERE id = :r AND status IN ('submitted', 'cancel_requested')""", {"r": run_id})
    return True


def released_payment(q: dict) -> dict:
    """The EventBridge entry for one released payment: Day 17's "Deposit Paid" or "Balance Paid"
    for a PO instalment, "Supplier Bill Paid" for a bill. paid_on is the UTC date of release."""
    return ledger_events.ledger_event(q, _dt(q["released_at"]).date(), q.get("usd_debited_minor"))
