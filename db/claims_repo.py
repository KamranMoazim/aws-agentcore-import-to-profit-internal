"""Day 13: the 95-of-100 case. Debit notes, the supplier credit ledger, and the shipment's
"Goods Received" event for the ledger.

The workflow (truemargin_stack/receiving.py, `truemargin-debit-note`) calls these in order:

    draft            the variance -> who bears it -> a numbered note and its PDF   (system)
    await_decision   store the task token, a person has 7 days                    (system)
    escalate         the week ran out: the controller is asked, 7 more days        (system)
    decide           approve credit, approve refund, or reject                      (a person, via the API)
    settle           raise the credit; apply it to the next open PO, or wait for the refund (system)

`decide` is the only step a person takes, and the only one that resumes the workflow. It
checks that the decider is a person and not the identity that drafted, records the decision
and resolves the day 12 exception in the same transaction as it sends the token back.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

from db import matching_repo, packing_repo
from db.executor import Executor
from db.purchasing_repo import NotFound
from truemargin.matching import debit_note as dn
from truemargin.matching import debit_note_pdf, liability
from truemargin.matching.debit_note import (
    BUYER,
    SYSTEM,
    DebitNote,
    Decision,
    NoteLine,
    Party,
    Settlement,
)
from truemargin.money import Money

GOODS_RECEIVED = "Goods Received"
CREDIT_APPLIED = "Supplier Credit Applied"
REFUND_APPROVED = "Supplier Refund Approved"
CLAIM_REJECTED = "Supplier Claim Rejected"
OPEN_FOR_CREDIT = ("draft", "issued", "confirmed", "shipped")      # a PO we still pay on


class Stale(ValueError):
    """The variance changed after the note was drafted: re-match and draft again, don't decide."""


def _json(v):
    return v if isinstance(v, (dict, list)) or v is None else json.loads(v)


def _d(v) -> date | None:
    if v is None:
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _dec(m: Money) -> str:
    """'110.00': the plain decimal the posting rules read with Money.of."""
    return f"{m.as_decimal():.2f}" if m.currency in ("USD", "CNY", "EUR", "GBP") else str(m.as_decimal())


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def pdf_key(sha256: str) -> str:
    return f"debit-notes/{sha256[:2]}/{sha256}.pdf"


# ---- who bears it -----------------------------------------------------------------------------------

def _facts(db: Executor, v: dict) -> dict:
    """Everything a note needs, from the documents the earlier days stored."""
    po = v["po_number"]
    hdr = db.execute("""
        SELECT p.incoterm, p.named_place, p.currency, s.code, s.name, s.address
        FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
        WHERE p.po_number = :p""", {"p": po})[0]
    res = db.execute("""
        SELECT invoiced, received, damaged, inputs FROM matching.match_result
        WHERE po_number = :p AND line_no = :l AND is_current""", {"p": po, "l": v["line_no"]})[0]
    inputs = _json(res["inputs"])
    invoices = inputs.get("invoices") or []
    doc_id = invoices[0]["documentId"] if invoices else None
    inv = db.execute("""
        SELECT ci.invoice_number, ci.invoice_date, ci.currency, l.unit_price_minor, l.description
        FROM docs.commercial_invoice ci JOIN docs.commercial_invoice_line l ON l.document_id = ci.document_id
        WHERE ci.document_id = :d AND upper(l.item_code) = :i ORDER BY l.line_no LIMIT 1""",
        {"d": doc_id, "i": v["item_code"]}) if doc_id else []
    pl = packing_repo.latest_packing_list(db, po)
    pline = next((ln for ln in pl[1].lines if ln.item_code.strip().upper() == v["item_code"]), None) if pl else None
    ship = db.execute("""SELECT s.shipment_ref FROM logistics.shipment s JOIN logistics.shipment_po sp
                         ON sp.shipment_id = s.id JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
                         WHERE p.po_number = :p""", {"p": po})
    wh = db.execute("""SELECT warehouse FROM inventory.receipt WHERE po_number = :p AND is_current
                       ORDER BY received_on DESC, id DESC LIMIT 1""", {"p": po})
    return {
        "incoterm": hdr["incoterm"], "named_place": hdr["named_place"],
        "supplier": Party(hdr["name"], hdr["address"]), "supplier_code": hdr["code"],
        "invoiced": int(res["invoiced"]), "received": int(res["received"] or 0), "damaged": int(res["damaged"] or 0),
        "document_id": doc_id,
        "invoice_number": inv[0]["invoice_number"] if inv else (invoices[0]["invoiceNumber"] if invoices else ""),
        "invoice_date": _d(inv[0]["invoice_date"]) if inv else None,
        "unit_price": Money(int(inv[0]["unit_price_minor"]), inv[0]["currency"].strip()) if inv else None,
        "description": inv[0]["description"] if inv else v["item_code"],
        "packing_list": pl[1].number if pl else None,
        "packed": pline.packed_quantity if pline else None,
        "cartons": pline.cartons if pline else None,
        "units_per_carton": pline.units_per_carton if pline else None,
        "carton_numbers": (f"{pline.carton_range.first}-{pline.carton_range.last}"
                           if pline and pline.carton_range else None),
        "shipment_ref": ship[0]["shipment_ref"] if len(ship) == 1 else None,
        "warehouse": (wh[0]["warehouse"] if wh else "") or "",
    }


def assess(db: Executor, variance_key: str) -> tuple[dict, dict, liability.Split]:
    """The current variance, the facts around it, and who bears it. NotFound if there is none."""
    v = matching_repo.variance(db, variance_key)
    if v is None:
        raise NotFound(f"no current variance {variance_key}")
    if v["kind"] != "quantity_short":
        raise ValueError(f"{variance_key} is a {v['kind']} variance; debit notes are for shorts")
    f = _facts(db, v)
    split = liability.split(f["invoiced"], f["packed"], f["received"], f["damaged"], f["incoterm"])
    return v, f, split


# ---- drafting -----------------------------------------------------------------------------------------

def _next_number(db: Executor, year: int) -> str:
    seq = db.execute("""
        INSERT INTO matching.note_counter (year, last_seq) VALUES (:y, 1)
        ON CONFLICT (year) DO UPDATE SET last_seq = matching.note_counter.last_seq + 1
        RETURNING last_seq""", {"y": year})[0]["last_seq"]
    return dn.number(year, int(seq))


def _note_row(db: Executor, note_number: str, lock: bool = False) -> dict:
    rows = db.execute(f"""SELECT * FROM matching.debit_note WHERE note_number = :n
                          {'FOR UPDATE' if lock else ''}""", {"n": note_number.strip().upper()})
    if not rows:
        raise NotFound(f"no debit note {note_number}")
    return rows[0]


def _as_note(r: dict, f: dict) -> DebitNote:
    cur = r["currency"].strip()
    return DebitNote(
        number=r["note_number"], issue_date=_d(r["issue_date"]), supplier_code=r["supplier_code"],
        supplier=f["supplier"], buyer=BUYER, po_number=r["po_number"], invoice_number=r["invoice_number"],
        invoice_date=f["invoice_date"], packing_list_number=f["packing_list"], carton_numbers=f["carton_numbers"],
        shipment_ref=r["shipment_ref"], received_on=f["received_on"], warehouse=f["warehouse"],
        incoterm=f["incoterm"], named_place=f["named_place"],
        line=NoteLine(item_code=r["item_code"], description=f["description"], sku=r["sku"],
                      invoiced=int(r["invoiced"]), packed=None if r["packed"] is None else int(r["packed"]),
                      cartons=f["cartons"], units_per_carton=f["units_per_carton"], received=int(r["received"]),
                      short=int(r["quantity"]), unit_price=Money(int(r["unit_price_minor"]), cur)),
        reason=r["reason"])


def _summary(r: dict) -> dict:
    cur = r["currency"].strip()
    return {"noteNumber": r["note_number"], "status": r["status"], "varianceKey": r["variance_key"],
            "supplierCode": r["supplier_code"], "poNumber": r["po_number"], "sku": r["sku"],
            "quantity": r["quantity"], "amount": str(Money(int(r["amount_minor"]), cur)),
            "draftPdfKey": r["draft_pdf_key"], "issuedPdfKey": r["issued_pdf_key"],
            "decision": r["decision"], "settlement": r["settlement"], "decidedBy": r["decided_by"],
            "escalations": r["escalations"]}


def draft(db: Executor, variance_key: str, *, issue_date: date, store_pdf: Callable[[str, bytes], None],
          drafted_by: str = SYSTEM) -> dict:
    """Draft the debit note for a short, once. Safe to call again: it returns the note it drafted.

    `store_pdf(key, data)` keeps the PDF (S3 in AWS, a folder in tests) under its own hash.
    Outcomes: drafted, exists, within_tolerance (accepted, nothing to claim), not_supplier
    (the loss was ours in transit: insurer or carrier, not a debit note).
    """
    with db.transaction() as tx:
        existing = tx.execute("SELECT * FROM matching.debit_note WHERE variance_key = :k", {"k": variance_key})
        if existing:
            return {"outcome": "exists", **_summary(existing[0])}
        v, f, split = assess(tx, variance_key)
        if v["within_tolerance"]:
            return {"outcome": "within_tolerance", "varianceKey": variance_key}
        qty = min(split.supplier_quantity, int(v["quantity"]))
        if qty <= 0:
            if v["exception_id"]:
                tx.execute("""UPDATE ops.exception SET owner_role = 'ops',
                                     evidence = evidence || CAST(:e AS jsonb)
                              WHERE id = :id AND status = 'open'""",
                           {"id": v["exception_id"], "e": {"liability": split.as_json()}})
            return {"outcome": "not_supplier", "varianceKey": variance_key, "liability": split.as_json()}
        price = f["unit_price"]
        if price is None:
            raise ValueError(f"{variance_key}: no invoice line to price the claim from")
        amount = price.times(qty)
        usd = amount.minor if amount.currency == "USD" else int(v["amount_usd_minor"]) * qty // int(v["quantity"])
        received_on = _d(v["occurred_on"])
        f["received_on"] = received_on
        reason = dn.compose_reason(
            item_code=v["item_code"], invoiced=f["invoiced"], packed=f["packed"], cartons=f["cartons"],
            units_per_carton=f["units_per_carton"], carton_numbers=f["carton_numbers"],
            packing_list_number=f["packing_list"], invoice_number=f["invoice_number"], received=f["received"],
            received_on=received_on, warehouse=f["warehouse"], short=qty)
        number = _next_number(tx, issue_date.year)
        row = {"note_number": number, "issue_date": issue_date, "supplier_code": f["supplier_code"],
               "po_number": v["po_number"], "invoice_number": f["invoice_number"], "shipment_ref": f["shipment_ref"],
               "item_code": v["item_code"], "sku": v["sku"], "invoiced": f["invoiced"], "packed": f["packed"],
               "received": f["received"], "quantity": qty, "unit_price_minor": price.minor,
               "currency": price.currency, "reason": reason}
        data = debit_note_pdf.render(_as_note(row, f))
        sha = _sha(data)
        store_pdf(pdf_key(sha), data)
        got = tx.execute("""
            INSERT INTO matching.debit_note (note_number, variance_key, exception_id, supplier_code, po_number, line_no,
                item_code, sku, shipment_ref, invoice_document_id, invoice_number, currency, invoiced, packed, received,
                quantity, unit_price_minor, amount_minor, amount_usd_minor, liability, reason, issue_date,
                draft_pdf_sha256, draft_pdf_key, drafted_by)
            VALUES (:n, :k, :exc, :sup, :po, :line, :item, :sku, :ship, :doc, :inv, :cur, :invoiced, :packed, :received,
                    :q, :price, :amt, :usd, CAST(:liab AS jsonb), :reason, :issued, :sha, :key, :by)
            RETURNING *""",
            {"n": number, "k": variance_key, "exc": v["exception_id"], "sup": f["supplier_code"],
             "po": v["po_number"], "line": v["line_no"], "item": v["item_code"], "sku": v["sku"],
             "ship": f["shipment_ref"], "doc": f["document_id"], "inv": f["invoice_number"], "cur": price.currency,
             "invoiced": f["invoiced"], "packed": f["packed"], "received": f["received"], "q": qty,
             "price": price.minor, "amt": amount.minor, "usd": usd, "liab": split.as_json(), "reason": reason,
             "issued": issue_date, "sha": sha, "key": pdf_key(sha), "by": drafted_by})
        return {"outcome": "drafted", "pdfSha256": sha, **_summary(got[0])}


def pdf_for(db: Executor, note_number: str, issued: bool = False) -> bytes:
    """Render a note's PDF again (the bytes match the stored hash: rendering is deterministic)."""
    r = _note_row(db, note_number)
    v = {"po_number": r["po_number"], "line_no": r["line_no"], "item_code": r["item_code"]}
    f = _facts(db, v)
    f["received_on"] = _received_on(db, r)
    note = _as_note(r, f)
    if not issued:
        return debit_note_pdf.render(note)
    applied = db.execute("""SELECT po_number FROM matching.supplier_credit WHERE debit_note_id = :id
                            AND kind = 'applied' ORDER BY id LIMIT 1""", {"id": r["id"]})
    return debit_note_pdf.render(note, issued=True, settlement=Settlement(r["settlement"]),
                                 applied_to=applied[0]["po_number"] if applied else None)


def _received_on(db: Executor, r: dict) -> date:
    v = matching_repo.variance(db, r["variance_key"])
    if v is not None:
        return _d(v["occurred_on"])
    return _d(r["issue_date"])


# ---- waiting for a person ----------------------------------------------------------------------------

def await_decision(db: Executor, note_number: str, token: str, now: datetime | None = None) -> dict:
    """The workflow is waiting: keep its token on the note, and give the decision a due date."""
    now = now or datetime.now(timezone.utc)
    with db.transaction() as tx:
        r = _note_row(tx, note_number, lock=True)
        if r["status"] not in ("draft", "pending_decision"):
            raise dn.NotAllowed(f"{r['note_number']} is {r['status']}: nothing to wait for")
        tx.execute("""UPDATE matching.debit_note SET status = 'pending_decision', task_token = :t,
                             token_stored_at = :now WHERE id = :id""", {"t": token, "now": now, "id": r["id"]})
        due = now + timedelta(days=dn.DECISION_DAYS)
        if r["exception_id"]:
            tx.execute("UPDATE ops.exception SET due_at = :due WHERE id = :id AND status = 'open'",
                       {"due": due, "id": r["exception_id"]})
        return {"noteNumber": r["note_number"], "status": "pending_decision", "dueAt": due.isoformat()}


def escalate(db: Executor, note_number: str, now: datetime | None = None) -> dict:
    """Nobody decided within the week: the controller owns it now, with another week."""
    now = now or datetime.now(timezone.utc)
    with db.transaction() as tx:
        r = _note_row(tx, note_number, lock=True)
        n = tx.execute("""UPDATE matching.debit_note SET escalations = escalations + 1 WHERE id = :id
                          RETURNING escalations""", {"id": r["id"]})[0]["escalations"]
        if r["exception_id"]:
            tx.execute("""UPDATE ops.exception SET owner_role = 'controller', due_at = :due,
                                 evidence = evidence || CAST(:e AS jsonb)
                          WHERE id = :id AND status = 'open'""",
                       {"due": now + timedelta(days=dn.DECISION_DAYS), "id": r["exception_id"],
                        "e": {"escalated": {"debitNote": r["note_number"], "times": n, "at": now.isoformat()}}})
        return {"noteNumber": r["note_number"], "attempts": int(n), "ownerRole": "controller"}


def decide(db: Executor, note_number: str, decision: str, reason: str | None, decider: str, *,
           system_roles: frozenset[str] = frozenset(), resume: Callable[[str, Decision, dict], None],
           now: datetime | None = None) -> dict:
    """A person decides. Records it, resolves the exception, and resumes the workflow, all or nothing.

    `resume(token, decision, output)` sends the token back (SendTaskSuccess, or SendTaskFailure
    for a rejection). If that call fails, the transaction rolls back and nothing is recorded.
    """
    now = now or datetime.now(timezone.utc)
    try:
        d = Decision(decision)
    except ValueError:
        raise dn.Invalid(f"decision must be one of {[x.value for x in Decision]}") from None
    reason = dn.check_reason(d, reason)
    with db.transaction() as tx:
        r = _note_row(tx, note_number, lock=True)
        if r["decided_by"]:
            raise dn.NotAllowed(f"{r['note_number']} was already decided by {r['decided_by']}")
        if r["status"] != "pending_decision" or not r["task_token"]:
            raise dn.NotAllowed(f"{r['note_number']} is {r['status']}, not waiting for a decision")
        dn.check_decider(decider, r["drafted_by"], system_roles)
        v = matching_repo.variance(tx, r["variance_key"])
        if v is None or int(v["quantity"]) < int(r["quantity"]):
            raise Stale(f"{r['variance_key']} is not what {r['note_number']} was drafted from any more: re-match")
        settlement = d.settlement
        status = "rejected" if d is Decision.REJECT else "approved"
        tx.execute("""
            UPDATE matching.debit_note SET status = :s, decision = :d, settlement = :set, decided_by = :by,
                   decided_at = :now, decision_reason = :reason, task_token = NULL
            WHERE id = :id""",
            {"s": status, "d": d.value, "set": settlement.value if settlement else None, "by": decider, "now": now,
             "reason": reason or None, "id": r["id"]})
        amount = Money(int(r["amount_minor"]), r["currency"].strip())
        text = {Decision.APPROVE_CREDIT: f"Debit note {r['note_number']} approved: {amount} credit against the next "
                                         f"{r['supplier_code']} PO",
                Decision.APPROVE_REFUND: f"Debit note {r['note_number']} approved: {amount} to be refunded by T/T",
                Decision.REJECT: f"Debit note {r['note_number']} rejected: {reason}"}[d]
        if r["exception_id"]:
            tx.execute("""UPDATE ops.exception SET status = 'resolved', resolved_at = :now,
                                 resolution = :text || ' (' || :by || ')'
                          WHERE id = :id AND status = 'open'""",
                       {"now": now, "text": text, "by": decider, "id": r["exception_id"]})
        out = {"noteNumber": r["note_number"], "decision": d.value,
               "settlement": settlement.value if settlement else None, "decidedBy": decider}
        resume(r["task_token"], d, out)
        return {**out, "status": status, "resolution": text}


# ---- settling ------------------------------------------------------------------------------------------

def next_open_po(db: Executor, supplier_code: str, currency: str, after_po: str, amount: Money) -> str | None:
    """The supplier's oldest open PO in the same currency, other than the short one, that the
    credit fits on. Credits already applied to it count against its total."""
    rows = db.execute("""
        SELECT pp.po_number FROM matching.po_payable pp
        JOIN purchasing.purchase_order p ON p.po_number = pp.po_number
        WHERE pp.supplier_code = :s AND pp.currency = :c AND pp.po_number <> :after
          AND p.status = ANY(string_to_array(:open, ',')) AND pp.payable_minor >= :amt
        ORDER BY p.order_date, p.po_number LIMIT 1""",
        {"s": supplier_code, "c": currency, "after": after_po, "amt": amount.minor, "open": ",".join(OPEN_FOR_CREDIT)})
    return rows[0]["po_number"] if rows else None


def _has_entry(db: Executor, key: str) -> bool:
    return bool(db.execute("SELECT 1 FROM matching.supplier_credit WHERE entry_key = :k", {"k": key}))


def _raise_credit(db: Executor, r: dict, by: str) -> None:
    if _has_entry(db, f"{r['note_number']}:raised"):
        return
    db.execute("""
        INSERT INTO matching.supplier_credit (entry_key, debit_note_id, supplier_code, currency, kind, amount_minor,
                                              recorded_by)
        VALUES (:k, :id, :s, :c, 'raised', :a, :by) ON CONFLICT (entry_key) DO NOTHING""",
        {"k": f"{r['note_number']}:raised", "id": r["id"], "s": r["supplier_code"], "c": r["currency"].strip(),
         "a": int(r["amount_minor"]), "by": by})


def _apply(db: Executor, r: dict, po_number: str, amount: Money, by: str) -> bool:
    """False when this note was already applied to this PO (the entry key says so; the trigger
    would refuse the second entry anyway, so we look first and answer plainly)."""
    if _has_entry(db, f"{r['note_number']}:applied:{po_number}"):
        return False
    got = db.execute("""
        INSERT INTO matching.supplier_credit (entry_key, debit_note_id, supplier_code, currency, kind, amount_minor,
                                              po_number, recorded_by)
        VALUES (:k, :id, :s, :c, 'applied', :a, :po, :by) ON CONFLICT (entry_key) DO NOTHING RETURNING id""",
        {"k": f"{r['note_number']}:applied:{po_number}", "id": r["id"], "s": r["supplier_code"],
         "c": amount.currency, "a": amount.minor, "po": po_number, "by": by})
    return bool(got)


def _remaining(db: Executor, note_id: int) -> int:
    return int(db.execute("""
        SELECT coalesce(sum(CASE WHEN kind = 'raised' THEN amount_minor ELSE -amount_minor END), 0) AS left_minor
        FROM matching.supplier_credit WHERE debit_note_id = :id""", {"id": note_id})[0]["left_minor"])


def _event(detail_type: str, detail: dict) -> dict:
    return {"detailType": detail_type, "detail": detail}


def settle(db: Executor, note_number: str, *, store_pdf: Callable[[str, bytes], None], on: date,
           by: str = SYSTEM) -> dict:
    """Carry out an approved decision. Safe to run again: entries are keyed, so nothing doubles.

    credit_next_po: raise the credit and take it off the supplier's next open PO; with no such
    PO yet the credit waits on the balance. refund: raise the credit; it is used up when the
    refund is recorded. Either way the issued PDF is stored, naming the settlement.
    """
    with db.transaction() as tx:
        r = _note_row(tx, note_number, lock=True)
        if r["status"] not in ("approved", "applied") or r["decision"] not in ("approve_credit", "approve_refund"):
            raise dn.NotAllowed(f"{r['note_number']} is {r['status']}: only an approved note is settled")
        _raise_credit(tx, r, by)
        amount = Money(int(r["amount_minor"]), r["currency"].strip())
        detail = {"note_number": r["note_number"], "supplier_code": r["supplier_code"], "currency": amount.currency,
                  "amount": _dec(amount), "shipment_ref": r["shipment_ref"]}
        applied_to = None
        event = None
        if r["settlement"] == Settlement.CREDIT_NEXT_PO.value:
            done = tx.execute("""SELECT po_number FROM matching.supplier_credit WHERE debit_note_id = :id
                                 AND kind = 'applied' ORDER BY id LIMIT 1""", {"id": r["id"]})
            applied_to = done[0]["po_number"] if done else next_open_po(
                tx, r["supplier_code"], amount.currency, r["po_number"], amount)
            if applied_to and not done:
                _apply(tx, r, applied_to, amount, by)
            if applied_to:
                event = _event(CREDIT_APPLIED, {"event_id": f"{r['note_number']}:applied:{applied_to}", **detail,
                                                "from_po_number": r["po_number"], "po_number": applied_to,
                                                "applied_on": on.isoformat()})
            outcome = "applied" if applied_to else "credit_waiting"
        else:
            event = _event(REFUND_APPROVED, {"event_id": f"{r['note_number']}:refund", **detail,
                                             "po_number": r["po_number"], "approved_on": on.isoformat()})
            outcome = "refund_requested"
        if not r["issued_pdf_sha256"]:
            f = _facts(tx, {"po_number": r["po_number"], "line_no": r["line_no"], "item_code": r["item_code"]})
            f["received_on"] = _received_on(tx, r)
            data = debit_note_pdf.render(_as_note(r, f), issued=True, settlement=Settlement(r["settlement"]),
                                         applied_to=applied_to)
            sha = _sha(data)
            store_pdf(pdf_key(sha), data)
            tx.execute("UPDATE matching.debit_note SET issued_pdf_sha256 = :s, issued_pdf_key = :k WHERE id = :id",
                       {"s": sha, "k": pdf_key(sha), "id": r["id"]})
        if outcome == "applied" and r["status"] == "approved":
            tx.execute("UPDATE matching.debit_note SET status = 'applied', applied_at = now() WHERE id = :id",
                       {"id": r["id"]})
        out = {"noteNumber": r["note_number"], "outcome": outcome, "appliedTo": applied_to,
               "balance": balance(tx, r["supplier_code"], amount.currency)}
        if event:
            out["event"] = event
        return out


def rejected(db: Executor, note_number: str, on: date) -> dict:
    """After a rejection: no credit. The event tells the ledger the claim is written off."""
    r = _note_row(db, note_number)
    if r["status"] != "rejected":
        raise dn.NotAllowed(f"{r['note_number']} is {r['status']}, not rejected")
    amount = Money(int(r["amount_minor"]), r["currency"].strip())
    return {"noteNumber": r["note_number"], "outcome": "rejected",
            "event": _event(CLAIM_REJECTED, {
                "event_id": f"{r['note_number']}:rejected", "note_number": r["note_number"],
                "supplier_code": r["supplier_code"], "po_number": r["po_number"], "shipment_ref": r["shipment_ref"],
                "currency": amount.currency, "amount": _dec(amount), "rejected_on": on.isoformat(),
                "reason": r["decision_reason"]})}


def apply_credit(db: Executor, note_number: str, po_number: str, by: str, amount: Money | None = None) -> dict:
    """Take an approved credit (all of what is left, or `amount`) off a later PO. Day 26's payment
    run calls this when a credit waited for the next order. A second call with the same note and
    PO is the same entry: it is refused, not doubled."""
    with db.transaction() as tx:
        r = _note_row(tx, note_number, lock=True)
        if r["decision"] != "approve_credit":
            raise dn.NotAllowed(f"{r['note_number']} was not approved as a credit")
        left = _remaining(tx, r["id"])
        amt = amount or Money(left, r["currency"].strip())
        if _has_entry(tx, f"{r['note_number']}:applied:{po_number.strip().upper()}"):
            raise dn.NotAllowed(f"{r['note_number']} is already applied to {po_number}")
        if amt.minor <= 0:
            raise dn.NotAllowed(f"{r['note_number']} has no credit left to apply")
        if not _apply(tx, r, po_number.strip().upper(), amt, by):
            raise dn.NotAllowed(f"{r['note_number']} is already applied to {po_number}")
        if _remaining(tx, r["id"]) == 0 and r["status"] == "approved":
            tx.execute("UPDATE matching.debit_note SET status = 'applied', applied_at = now() WHERE id = :id",
                       {"id": r["id"]})
        return {"noteNumber": r["note_number"], "appliedTo": po_number, "amount": str(amt),
                "left": str(Money(_remaining(tx, r["id"]), amt.currency))}


def record_refund(db: Executor, note_number: str, amount: Money, reference: str, by: str) -> dict:
    """The supplier's T/T came in. Uses the credit up; the note is applied when nothing is left."""
    with db.transaction() as tx:
        r = _note_row(tx, note_number, lock=True)
        if r["decision"] != "approve_refund":
            raise dn.NotAllowed(f"{r['note_number']} was not approved as a refund")
        tx.execute("""
            INSERT INTO matching.supplier_credit (entry_key, debit_note_id, supplier_code, currency, kind,
                                                  amount_minor, reference, recorded_by)
            VALUES (:k, :id, :s, :c, 'refunded', :a, :ref, :by)""",
            {"k": f"{r['note_number']}:refunded:{reference}", "id": r["id"], "s": r["supplier_code"],
             "c": amount.currency, "a": amount.minor, "ref": reference, "by": by})
        left = _remaining(tx, r["id"])
        if left == 0 and r["status"] == "approved":
            tx.execute("UPDATE matching.debit_note SET status = 'applied', applied_at = now() WHERE id = :id",
                       {"id": r["id"]})
        return {"noteNumber": r["note_number"], "left": str(Money(left, amount.currency))}


# ---- reading -------------------------------------------------------------------------------------------

def note(db: Executor, note_number: str) -> dict:
    r = _note_row(db, note_number)
    entries = db.execute("""SELECT entry_key, kind, amount_minor, currency, po_number, reference,
                                   recorded_at::text AS at FROM matching.supplier_credit
                            WHERE debit_note_id = :id ORDER BY id""", {"id": r["id"]})
    return {**_summary(r), "reason": r["reason"], "liability": _json(r["liability"]),
            "decisionReason": r["decision_reason"], "issueDate": str(r["issue_date"]),
            "credit": [{"entryKey": e["entry_key"], "kind": e["kind"], "poNumber": e["po_number"],
                        "reference": e["reference"], "amount": str(Money(int(e["amount_minor"]), e["currency"].strip()))}
                       for e in entries]}


def balance(db: Executor, supplier_code: str, currency: str) -> str:
    rows = db.execute("""SELECT balance_minor FROM matching.supplier_credit_balance
                         WHERE supplier_code = :s AND currency = :c""", {"s": supplier_code, "c": currency})
    return str(Money(int(rows[0]["balance_minor"]) if rows else 0, currency))


def supplier_credit(db: Executor, supplier_code: str) -> dict:
    code = supplier_code.strip().upper()
    rows = db.execute("""SELECT currency, raised_minor, applied_minor, refunded_minor, balance_minor
                         FROM matching.supplier_credit_balance WHERE supplier_code = :s ORDER BY currency""",
                      {"s": code})
    return {"supplierCode": code, "balances": [{
        "currency": r["currency"].strip(),
        **{k: str(Money(int(r[f"{k}_minor"]), r["currency"].strip()))
           for k in ("raised", "applied", "refunded", "balance")}} for r in rows]}


def po_payable(db: Executor, po_number: str) -> dict:
    rows = db.execute("SELECT * FROM matching.po_payable WHERE po_number = :p", {"p": po_number.strip().upper()})
    if not rows:
        raise NotFound(f"{po_number} is not a PO we issued")
    r = rows[0]
    cur = r["currency"].strip()
    return {"poNumber": r["po_number"], "currency": cur, "total": str(Money(int(r["total_minor"]), cur)),
            "credits": str(Money(int(r["credits_minor"]), cur)), "payable": str(Money(int(r["payable_minor"]), cur))}


# ---- after a match: what to draft, and the shipment's Goods Received ------------------------------------

def to_draft(db: Executor, po_number: str) -> list[str]:
    """Shorts outside tolerance on this PO that have no debit note yet."""
    return [r["variance_key"] for r in db.execute("""
        SELECT v.variance_key FROM matching.current_variance v
        WHERE v.po_number = :p AND v.kind = 'quantity_short' AND NOT v.within_tolerance
          AND NOT EXISTS (SELECT 1 FROM matching.debit_note n WHERE n.variance_key = v.variance_key)
        ORDER BY v.variance_key""", {"p": po_number})]


def goods_received(db: Executor, shipment_ref: str) -> tuple[dict | None, str]:
    """The ledger's "Goods Received" detail for a shipment, once every PO in it is counted and matched.

    `short` lists what we claim from suppliers: shorts outside tolerance, the part the factory
    never packed, at the billed price in USD. A short inside tolerance is absorbed into the
    cost of what arrived. A loss in transit under FOB is ours (insurer or carrier) and stays
    with the goods until that claim is made.
    """
    pos = [r["po_number"] for r in db.execute("""
        SELECT p.po_number, p.status FROM logistics.shipment s
        JOIN logistics.shipment_po sp ON sp.shipment_id = s.id
        JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
        WHERE s.shipment_ref = :s ORDER BY p.po_number""", {"s": shipment_ref})]
    if not pos:
        return None, f"{shipment_ref} has no POs"
    short: list[dict] = []
    for po in pos:
        st = db.execute("SELECT status FROM purchasing.purchase_order WHERE po_number = :p", {"p": po})[0]["status"]
        if st not in ("received", "closed"):
            return None, f"{po} is still receiving"
        lines = db.execute("""SELECT status FROM matching.match_result WHERE po_number = :p AND is_current""", {"p": po})
        if not lines:
            return None, f"{po} has not been matched"
        if any(ln["status"] in ("awaiting_receipt", "partial") for ln in lines):
            return None, f"{po} has lines still waiting for a count"
        for v in db.execute("""SELECT variance_key FROM matching.current_variance
                               WHERE po_number = :p AND kind = 'quantity_short' AND NOT within_tolerance
                               ORDER BY variance_key""", {"p": po}):
            var, f, split = assess(db, v["variance_key"])
            qty = min(split.supplier_quantity, int(var["quantity"]))
            if qty <= 0 or f["unit_price"] is None:
                continue
            usd = (f["unit_price"].times(qty).minor if f["unit_price"].currency == "USD"
                   else int(var["amount_usd_minor"]) * qty // int(var["quantity"]))
            short.append({"po_number": po, "supplier_code": f["supplier_code"], "sku": var["sku"], "quantity": qty,
                          "claim_amount": _dec(Money(usd, "USD"))})
    last = db.execute("""SELECT max(received_on)::text AS d FROM inventory.receipt
                         WHERE is_current AND po_number = ANY(string_to_array(:pos, ','))""",
                      {"pos": ",".join(pos)})[0]["d"]
    return ({"event_id": f"receipt:{shipment_ref}", "shipment_ref": shipment_ref, "received_on": str(last)[:10],
             "short": short}, "ready")


def shipment_of(db: Executor, po_number: str) -> str | None:
    rows = db.execute("""SELECT s.shipment_ref FROM logistics.shipment s JOIN logistics.shipment_po sp
                         ON sp.shipment_id = s.id JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
                         WHERE p.po_number = :p""", {"p": po_number})
    return rows[0]["shipment_ref"] if len(rows) == 1 else None


def content_hash(detail_type: str, detail: dict) -> str:
    body = json.dumps({"type": detail_type, "detail": detail}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def sent_before(db: Executor, detail_type: str, detail: dict) -> str:
    """'new' (not sent yet), 'same' (sent with this content), or 'changed' (sent with other content:
    the ledger refuses a reused event id, so it must not go out again; a correcting event is day 19's)."""
    rows = db.execute("SELECT content_hash FROM matching.event_sent WHERE event_id = :e", {"e": detail["event_id"]})
    if not rows:
        return "new"
    return "same" if rows[0]["content_hash"] == content_hash(detail_type, detail) else "changed"


def mark_sent(db: Executor, detail_type: str, detail: dict) -> None:
    db.execute("""INSERT INTO matching.event_sent (event_id, detail_type, detail, content_hash)
                  VALUES (:e, :t, CAST(:d AS jsonb), :h) ON CONFLICT (event_id) DO NOTHING""",
               {"e": detail["event_id"], "t": detail_type, "d": detail, "h": content_hash(detail_type, detail)})
