"""Letters to suppliers and bank-change reports, in Aurora (V021__supplier_comms.sql).

The agent's tool Lambda calls `letter_facts` and `save_draft`. The inbox API calls `send_begin`,
`mark_sent`, `mark_failed` and `reject` for a person. The mail screen calls `report_bank_change`.
Nothing here reads or writes a payee's bank details or a payment.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from db import exceptions_repo
from db.executor import DatabaseError, Executor
from truemargin.comms import bank_change, letters
from truemargin.exceptions import lifecycle

SYSTEM = lifecycle.Actor("system:supplier-comms", "system")
MAIL_SCREEN = "system:mail-screen"
LIVE = ("drafted", "sending", "send_failed")


class NotFound(LookupError):
    pass


class Refused(Exception):
    """A person asked for something the rules don't allow; the message says why."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _j(v):
    return json.loads(v) if isinstance(v, str) else v


# ---- contacts ----------------------------------------------------------------------------------

def add_contact(db: Executor, supplier_code: str, role: str, name: str, email: str, phone: str,
                entered_by: str) -> int:
    rows = db.execute("""
        INSERT INTO master.supplier_contact (supplier_id, role, name, email, phone, entered_by)
        SELECT id, :role, :name, lower(:email), :phone, :by FROM master.supplier WHERE code = :s
        RETURNING id""", {"role": role, "name": name, "email": email, "phone": phone, "by": entered_by,
                          "s": supplier_code})
    if not rows:
        raise NotFound(f"supplier {supplier_code}")
    return rows[0]["id"]


def supplier(db: Executor, code: str) -> dict:
    rows = db.execute("SELECT id, code, name, country FROM master.supplier WHERE code = :c", {"c": code})
    if not rows:
        raise NotFound(f"supplier {code}")
    r = dict(rows[0])
    r["country"] = (r["country"] or "").strip()
    return r


def contact_for(db: Executor, supplier_code: str, role: str) -> dict | None:
    """The contact a letter goes to: the role's newest active contact, else any active one."""
    rows = db.execute("""
        SELECT c.id, c.role, c.name, c.email, c.phone FROM master.supplier_contact c
        JOIN master.supplier s ON s.id = c.supplier_id
        WHERE s.code = :s AND c.active ORDER BY (c.role = :r) DESC, c.id DESC LIMIT 1""",
                      {"s": supplier_code, "r": role})
    return dict(rows[0]) if rows else None


def callback_number(db: Executor, supplier_code: str) -> dict | None:
    """The number the controller calls to check a bank change: one already in the supplier master,
    accounts first. Never one from the email."""
    rows = db.execute("""
        SELECT c.name, c.phone, c.role, c.entered_at FROM master.supplier_contact c
        JOIN master.supplier s ON s.id = c.supplier_id
        WHERE s.code = :s AND c.active AND c.phone <> ''
        ORDER BY (c.role = 'accounts') DESC, c.id LIMIT 1""", {"s": supplier_code})
    return dict(rows[0]) if rows else None


def supplier_domains(db: Executor) -> dict[str, str]:
    """Email domain -> supplier code, from the contacts on file. A domain two suppliers share maps
    to neither."""
    seen: dict[str, set[str]] = {}
    for r in db.execute("""SELECT s.code, c.email FROM master.supplier_contact c
                           JOIN master.supplier s ON s.id = c.supplier_id WHERE c.active"""):
        seen.setdefault(bank_change.domain(r["email"]), set()).add(r["code"])
    return {d: next(iter(codes)) for d, codes in seen.items() if len(codes) == 1}


# ---- facts --------------------------------------------------------------------------------------

def _invoice_number(db: Executor, ex: dict) -> str | None:
    if ex.get("document_id"):
        rows = db.execute("SELECT invoice_number FROM docs.commercial_invoice WHERE document_id = :d",
                          {"d": ex["document_id"]})
        if rows:
            return rows[0]["invoice_number"]
    ev = ex.get("evidence") or {}
    for inv in (ev.get("inputs") or {}).get("invoices") or []:
        if inv.get("invoiceNumber"):
            return inv["invoiceNumber"]
    return ev.get("invoiceNumber")


def _short_lines(ex: dict) -> list[dict]:
    """Units invoiced and not received, from the matcher's evidence (day 12)."""
    line = (ex.get("evidence") or {}).get("line") or {}
    if line.get("itemCode") and line.get("invoiced") is not None and line.get("received") is not None:
        short = int(line["invoiced"]) - int(line["received"])
        if short > 0:
            return [{"item_code": line["itemCode"], "invoiced": int(line["invoiced"]),
                     "received": int(line["received"]), "short": short}]
    return []


def _decided(db: Executor, exception_id: int) -> dict:
    """The debit note a person approved for this exception. Day 13's note (matching.debit_note) when
    there is one, approved or applied; otherwise the newest inbox event that carries a debit note's
    number (day 24's approval of a triage proposal)."""
    notes = db.execute("""SELECT note_number, amount_minor, currency FROM matching.debit_note
                          WHERE exception_id = :i AND status IN ('approved', 'applied')
                          ORDER BY id DESC LIMIT 1""", {"i": exception_id})
    if notes:
        n = notes[0]
        return {"debit_note_ref": n["note_number"], "amount_minor": int(n["amount_minor"]),
                "currency": str(n["currency"]).strip(), "source": "matching.debit_note"}
    rows = db.execute("""SELECT details FROM ops.exception_event WHERE exception_id = :i
                         AND details->>'debit_note_ref' IS NOT NULL ORDER BY id DESC LIMIT 1""", {"i": exception_id})
    return _j(rows[0]["details"]) if rows else {}


def _shipment_supplier(db: Executor, shipment_ref: str) -> tuple[str | None, str | None]:
    rows = db.execute("""SELECT DISTINCT po.po_number, s.code FROM logistics.shipment sh
                         JOIN logistics.shipment_po sp ON sp.shipment_id = sh.id
                         JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
                         JOIN master.supplier s ON s.id = po.supplier_id
                         WHERE sh.shipment_ref = :r ORDER BY po.po_number""", {"r": shipment_ref})
    if len({r["code"] for r in rows}) != 1:
        return None, None
    return rows[0]["po_number"], rows[0]["code"]


def letter_facts(db: Executor, exception_id: int, kind: str) -> dict:
    k = letters.get(kind)
    ex = exceptions_repo.get(db, exception_id)
    extra: dict = {"invoice_number": _invoice_number(db, ex), "lines": _short_lines(ex)}
    sup_code = ex.get("supplier_code")
    if kind == "delay_inquiry":
        ev = ex.get("evidence") or {}
        extra["planned"] = ev.get("originalEta") or ev.get("planned")
        extra["latest"] = ev.get("currentEta") or ev.get("latest")
        if ex.get("shipment_ref") and not (sup_code and ex.get("po_number")):
            po, code = _shipment_supplier(db, ex["shipment_ref"])
            extra["po_number"], sup_code = po, sup_code or code
    if not sup_code:
        raise letters.LetterError("this exception names no single supplier to write to")
    sup = supplier(db, sup_code)
    facts = letters.build_facts(kind, ex, sup, _decided(db, exception_id), extra)
    missing = letters.missing_facts(kind, facts)
    return {"kind": kind, "title": k.title, "exceptionId": exception_id, "language": letters.language_for(sup["country"]),
            "facts": facts, "factsHash": letters.facts_hash(facts), "missing": missing, "asks": k.asks,
            "contactRole": k.contact_role}


# ---- drafts -------------------------------------------------------------------------------------

def save_draft(db: Executor, exception_id: int, kind: str, facts_hash: str, draft: letters.Draft,
               drafted_by: str) -> dict:
    """Check and store a draft. Returns {"saved": False, "problems": [...]} when it fails a check."""
    f = letter_facts(db, exception_id, kind)
    if f["missing"]:
        return {"saved": False, "problems": [f"the letter can't be written yet: {', '.join(f['missing'])} missing"]}
    if facts_hash != f["factsHash"]:
        return {"saved": False, "problems": ["the facts changed since you read them; call get_letter_facts again"]}
    problems = letters.check(kind, f["facts"], f["language"], draft)
    if problems:
        return {"saved": False, "problems": problems}
    with db.transaction() as tx:
        old = tx.execute("""SELECT id, status FROM ops.supplier_letter WHERE exception_id = :e AND kind = :k
                            AND status IN ('drafted', 'sending', 'send_failed') FOR UPDATE""",
                         {"e": exception_id, "k": kind})
        if old and old[0]["status"] != "drafted":
            return {"saved": False, "problems": [f"a person is already sending letter {old[0]['id']}"]}
        if old:
            tx.execute("UPDATE ops.supplier_letter SET status = 'superseded' WHERE id = :i", {"i": old[0]["id"]})
        new_id = tx.execute("""
            INSERT INTO ops.supplier_letter (exception_id, kind, supplier_code, language, facts, facts_hash,
                draft_subject_en, draft_body_en, draft_subject_zh, draft_body_zh, drafted_by)
            VALUES (:e, :k, :s, :lang, CAST(:facts AS jsonb), :h, :se, :be, :sz, :bz, :by) RETURNING id""",
            {"e": exception_id, "k": kind, "s": f["facts"]["supplier_code"], "lang": f["language"],
             "facts": json.dumps(f["facts"], default=str), "h": f["factsHash"], "se": draft.subject_en.strip(),
             "be": draft.body_en.strip(), "sz": draft.subject_zh.strip(), "bz": draft.body_zh.strip(),
             "by": drafted_by})[0]["id"]
    return {"saved": True, "draftId": new_id, "replaced": old[0]["id"] if old else None,
            "message": "Stored for a person to read and send. Nothing was sent."}


def _letter(r: dict) -> dict:
    out = dict(r)
    out["facts"] = _j(out.get("facts"))
    return out


def get_letter(db: Executor, letter_id: int) -> dict:
    rows = db.execute("SELECT * FROM ops.supplier_letter WHERE id = :i", {"i": letter_id})
    if not rows:
        raise NotFound(f"letter {letter_id}")
    return _letter(rows[0])


def letters_for(db: Executor, exception_id: int) -> list[dict]:
    return [_letter(r) for r in db.execute(
        "SELECT * FROM ops.supplier_letter WHERE exception_id = :e ORDER BY id DESC", {"e": exception_id})]


def _may_act(actor: lifecycle.Actor, ex: dict) -> None:
    if actor.kind != "person":
        raise Refused("only a person sends or rejects a letter")
    if not actor.is_controller and ex["owner_role"] not in actor.roles:
        raise Refused(f"this exception belongs to {ex['owner_role']}")


def send_begin(db: Executor, letter_id: int, actor: lifecycle.Actor, edits: dict | None = None,
               now: datetime | None = None) -> dict:
    """A person approves a letter to go: what they saw, or their edit of it. The recipient is copied
    from the supplier master now. Returns the row to hand to SES; mark_sent or mark_failed follows."""
    now = now or _now()
    edits = {k: (v or "").strip() for k, v in (edits or {}).items()
             if k in ("subject_en", "body_en", "subject_zh", "body_zh") and v is not None}
    with db.transaction() as tx:
        rows = tx.execute("SELECT * FROM ops.supplier_letter WHERE id = :i FOR UPDATE", {"i": letter_id})
        if not rows:
            raise NotFound(f"letter {letter_id}")
        row = _letter(rows[0])
        ex = exceptions_repo.get(tx, row["exception_id"])
        _may_act(actor, ex)
        if actor.id == row["drafted_by"]:
            raise Refused("whoever drafted a letter can't also send it")
        if row["status"] == "send_failed":
            if actor.id != row["decided_by"]:
                raise Refused(f"{row['decided_by']} approved this letter; only they retry it")
            tx.execute("UPDATE ops.supplier_letter SET status = 'sending', failure = NULL WHERE id = :i",
                       {"i": letter_id})
            return get_letter(tx, letter_id)
        if row["status"] != "drafted":
            raise Refused(f"letter {letter_id} is {row['status']}")
        final = letters.Draft(edits.get("subject_en", row["draft_subject_en"]), edits.get("body_en", row["draft_body_en"]),
                              edits.get("subject_zh", row["draft_subject_zh"]), edits.get("body_zh", row["draft_body_zh"]))
        problems = letters.check(row["kind"], row["facts"], row["language"], final, strict_numbers=False)
        if problems:
            raise Refused("; ".join(problems))
        contact = contact_for(tx, row["supplier_code"], letters.get(row["kind"]).contact_role)
        if contact is None:
            raise Refused(f"{row['supplier_code']} has no contact in the supplier master to send to")
        edited = (final.subject_en, final.body_en, final.subject_zh, final.body_zh) != (
            row["draft_subject_en"], row["draft_body_en"], row["draft_subject_zh"], row["draft_body_zh"])
        try:
            tx.execute("""UPDATE ops.supplier_letter SET status = 'sending', decided_by = :by, decided_at = :at,
                              subject_en = :se, body_en = :be, subject_zh = :sz, body_zh = :bz, edited = :ed,
                              contact_id = :c, to_address = :to WHERE id = :i""",
                       {"by": actor.id, "at": now, "se": final.subject_en, "be": final.body_en,
                        "sz": final.subject_zh, "bz": final.body_zh, "ed": edited, "c": contact["id"],
                        "to": contact["email"], "i": letter_id})
        except DatabaseError as e:
            raise Refused(str(e)) from e
        return get_letter(tx, letter_id)


def mark_sent(db: Executor, letter_id: int, ses_message_id: str, now: datetime | None = None) -> dict:
    now = now or _now()
    row = get_letter(db, letter_id)
    db.execute("""UPDATE ops.supplier_letter SET status = 'sent', sent_at = :at, ses_message_id = :m
                  WHERE id = :i AND status = 'sending'""", {"at": now, "m": ses_message_id, "i": letter_id})
    k = letters.get(row["kind"])
    exceptions_repo.act(db, row["exception_id"], lifecycle.Event(
        "comment", note=f"{k.title} sent to {row['to_address']}, approved by {row['decided_by']}"
                        f"{' after editing the draft' if row['edited'] else ''}.",
        details={"letterId": letter_id, "sesMessageId": ses_message_id}), SYSTEM, now)
    return get_letter(db, letter_id)


def mark_failed(db: Executor, letter_id: int, failure: str) -> dict:
    db.execute("""UPDATE ops.supplier_letter SET status = 'send_failed', failure = :f
                  WHERE id = :i AND status = 'sending'""", {"f": failure[:500], "i": letter_id})
    return get_letter(db, letter_id)


def reject(db: Executor, letter_id: int, actor: lifecycle.Actor, reason: str, now: datetime | None = None) -> dict:
    now = now or _now()
    if not (reason or "").strip():
        raise Refused("say why the letter should not go")
    row = get_letter(db, letter_id)
    _may_act(actor, exceptions_repo.get(db, row["exception_id"]))
    if row["status"] not in ("drafted", "send_failed"):
        raise Refused(f"letter {letter_id} is {row['status']}")
    try:
        if row["status"] == "drafted":
            db.execute("""UPDATE ops.supplier_letter SET status = 'rejected', decided_by = :by, decided_at = :at,
                          reject_reason = :r WHERE id = :i""",
                       {"by": actor.id, "at": now, "r": reason.strip(), "i": letter_id})
        else:
            db.execute("UPDATE ops.supplier_letter SET status = 'rejected', reject_reason = :r WHERE id = :i",
                       {"r": reason.strip(), "i": letter_id})
    except DatabaseError as e:
        raise Refused(str(e)) from e
    return get_letter(db, letter_id)


# ---- bank changes -------------------------------------------------------------------------------

def report_bank_change(db: Executor, inbound_message_id: int, body: bank_change.Body,
                       screened: bank_change.Screened, now: datetime | None = None) -> tuple[int, bool]:
    """Raise a vendor_bank_change exception for a flagged email and record the report. Returns
    (exception id, created). The email's account details go nowhere: the excerpt is redacted, and
    nothing here writes a payee's bank details."""
    now = now or _now()
    sender_domain = bank_change.domain(body.from_address)
    code = supplier_domains(db).get(sender_domain)
    sup = supplier(db, code) if code else None
    callback = callback_number(db, code) if code else None
    signals = [bank_change.SIGNAL_TEXT.get(s, s) for s in screened.signals]
    who = sup["name"] if sup else f"someone at {sender_domain or 'an unknown address'}"
    title = f"An email asks to pay {sup['name'] if sup else 'a supplier'} at a new bank account"
    detail = (f"{who} wrote on {now.date().isoformat()} asking to change where we pay. "
              + ("Call back on the number in the supplier master: "
                 f"{callback['name']}, {callback['phone']}. " if callback else
                 "No call-back number is on file; get one from a source you already trust, not this email. ")
              + "Nothing is paid to this supplier until this is settled.")
    evidence = {"inboundMessageId": inbound_message_id, "from": body.from_address, "replyTo": body.reply_to,
                "subject": bank_change.redact(body.subject)[:200], "reasons": list(screened.reasons),
                "signals": signals, "excerpt": screened.excerpt,
                "callback": {"name": callback["name"], "phone": callback["phone"], "source": "vendor_master"}
                if callback else None}
    ex_id, created = exceptions_repo.raise_exception(
        db, key=f"bank_change:message:{inbound_message_id}", type="vendor_bank_change", title=title, detail=detail,
        source_code="bank_change_email", supplier_code=code, evidence=evidence, raised_by=MAIL_SCREEN, now=now)
    db.execute("""INSERT INTO ops.bank_change_report (inbound_message_id, from_address, supplier_code, reasons,
                      signals, excerpt, exception_id, created_at)
                  VALUES (:m, :f, :s, CAST(:r AS text[]), CAST(:sig AS text[]), :x, :e, :at)
                  ON CONFLICT (inbound_message_id) DO NOTHING""",
               {"m": inbound_message_id, "f": body.from_address, "s": code,
                "r": "{" + ",".join(screened.reasons) + "}", "sig": "{" + ",".join(screened.signals) + "}",
                "x": screened.excerpt, "e": ex_id, "at": now})
    return ex_id, created
