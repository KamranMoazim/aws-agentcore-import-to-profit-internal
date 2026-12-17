"""Store inbound mail, documents, extracted fields, invoices and their checks."""
from __future__ import annotations

from dataclasses import dataclass

from db import purchasing_repo
from db.executor import DatabaseError, Executor
from truemargin import invoices
from truemargin.bda import Extraction
from truemargin.mail import InboundMail
from truemargin.purchasing import PurchaseOrder


@dataclass(frozen=True)
class Registered:
    document_id: int
    duplicate: bool
    status: str


def record_message(db: Executor, mail: InboundMail, s3_key: str) -> int:
    rows = db.execute("""
        INSERT INTO docs.inbound_message (message_id, from_address, subject, sent_at, spf, dkim,
                                          spam_verdict, virus_verdict, s3_key, skipped)
        VALUES (:mid, :sender, :subject, CAST(:sent AS timestamptz), :spf, :dkim, :spam, :virus, :key,
                CAST(:skipped AS jsonb))
        ON CONFLICT (message_id) DO UPDATE SET s3_key = docs.inbound_message.s3_key
        RETURNING id""",
        {"mid": mail.message_id, "sender": mail.from_address, "subject": mail.subject,
         "sent": mail.received_at, "spf": mail.spf, "dkim": mail.dkim, "spam": mail.spam_verdict,
         "virus": mail.virus_verdict, "key": s3_key, "skipped": list(mail.skipped)})
    return rows[0]["id"]


def register(db: Executor, *, sha256: str, bucket: str, key: str, file_name: str, size: int,
             message_id: int | None = None) -> Registered:
    """Insert the document if its hash is new; record the sighting either way."""
    with db.transaction() as tx:
        rows = tx.execute("""
            INSERT INTO docs.document (sha256, s3_bucket, s3_key, file_name, size_bytes, first_message_id)
            VALUES (:sha, :bucket, :key, :name, :size, :msg)
            ON CONFLICT (sha256) DO NOTHING
            RETURNING id, status""",
            {"sha": sha256, "bucket": bucket, "key": key, "name": file_name, "size": size, "msg": message_id})
        duplicate = not rows
        if duplicate:
            rows = tx.execute("SELECT id, status FROM docs.document WHERE sha256 = :sha", {"sha": sha256})
        doc_id = rows[0]["id"]
        tx.execute("""
            INSERT INTO docs.document_sighting (document_id, inbound_message_id, s3_key)
            VALUES (:doc, :msg, :key)""", {"doc": doc_id, "msg": message_id, "key": key})
    return Registered(doc_id, duplicate, rows[0]["status"])


def mark(db: Executor, document_id: int, status: str, *, invocation_arn: str | None = None,
         error: str | None = None) -> None:
    db.execute("""
        UPDATE docs.document
        SET status = :status,
            bda_invocation_arn = COALESCE(:arn, bda_invocation_arn),
            error = :error
        WHERE id = :id""", {"status": status, "arn": invocation_arn, "error": error, "id": document_id})


def location(db: Executor, document_id: int) -> dict:
    rows = db.execute("SELECT s3_bucket, s3_key, status FROM docs.document WHERE id = :id", {"id": document_id})
    if not rows:
        raise purchasing_repo.NotFound(f"document {document_id}")
    return rows[0]


def _supplier(db: Executor, po: PurchaseOrder | None, seller_name: str) -> dict | None:
    if po:
        rows = db.execute("SELECT id, code, name, bank_swift, bank_account_last4 FROM master.supplier WHERE code = :c",
                          {"c": po.supplier_code})
    else:
        rows = db.execute("""
            SELECT id, code, name, bank_swift, bank_account_last4 FROM master.supplier
            WHERE lower(regexp_replace(name, '[^A-Za-z]', '', 'g'))
                = lower(regexp_replace(:n, '[^A-Za-z]', '', 'g'))""", {"n": seller_name})
    return rows[0] if rows else None


def save_invoice_extraction(db: Executor, document_id: int, ex: Extraction) -> dict:
    """Store every field, parse the invoice, check it against its PO, and set the status.

    Returns a short summary for the workflow: status and the check codes.
    """
    parsed = invoices.from_extraction(ex)
    checks = list(parsed.checks)
    inv = parsed.invoice
    po = None
    po_id = None
    if inv and inv.po_number:
        try:
            po = purchasing_repo.get(db, inv.po_number)
            po_id = db.execute("SELECT id FROM purchasing.purchase_order WHERE po_number = :p",
                               {"p": inv.po_number})[0]["id"]
        except purchasing_repo.NotFound:
            checks.append(invoices.Check("po_not_found", "error", f"{inv.po_number} is not a PO we issued", "po_number"))
    elif inv:
        checks.append(invoices.Check("no_po_number", "error", "the invoice quotes no PO number", "po_number"))
    supplier = _supplier(db, po, inv.seller_name) if inv else None
    if inv and po:
        checks.extend(invoices.check_against_po(inv, po, supplier))
        if supplier and not _same_name(inv.seller_name, supplier["name"]):
            checks.append(invoices.Check("seller_not_po_supplier", "error",
                                         f"invoice is from {inv.seller_name!r}, {po.po_number} was placed with "
                                         f"{supplier['name']!r}", "seller_name"))

    try:
        with db.transaction() as tx:
            tx.execute("DELETE FROM docs.extracted_field WHERE document_id = :d", {"d": document_id})
            tx.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": document_id})
            tx.execute("DELETE FROM docs.commercial_invoice WHERE document_id = :d", {"d": document_id})
            store_fields(tx, document_id, ex)
            if inv:
                tx.execute("""
                    INSERT INTO docs.commercial_invoice (document_id, supplier_id, purchase_order_id, invoice_number,
                        invoice_date, po_number, incoterm, named_place, currency, total_minor, deposit_minor, balance_minor)
                    VALUES (:d, :sup, :po, :num, :dt, :pon, :inc, :place, :cur, :total, :dep, :bal)""",
                    {"d": document_id, "sup": supplier["id"] if supplier else None, "po": po_id,
                     "num": inv.invoice_number, "dt": inv.invoice_date, "pon": inv.po_number, "inc": inv.incoterm,
                     "place": inv.named_place, "cur": inv.currency, "total": inv.total.minor,
                     "dep": inv.deposit_received.minor if inv.deposit_received else None,
                     "bal": inv.balance_due.minor if inv.balance_due else None})
                for ln in inv.lines:
                    tx.execute("""
                        INSERT INTO docs.commercial_invoice_line (document_id, line_no, item_code, description, hs_code,
                            origin_country, quantity, unit, unit_price_minor, amount_minor)
                        VALUES (:d, :n, :code, :descr, :hs, :origin, :qty, :unit, :price, :amount)""",
                        {"d": document_id, "n": ln.line_no, "code": ln.item_code, "descr": ln.description,
                         "hs": ln.hs_code, "origin": ln.origin, "qty": ln.quantity, "unit": ln.unit,
                         "price": ln.unit_price.minor, "amount": ln.amount.minor})
            status = "needs_review" if any(c.severity == "error" for c in checks) else "extracted"
            store_checks(tx, document_id, checks)
            finish(tx, document_id, status, ex)
    except DatabaseError as e:
        if e.kind != "unique":
            raise
        # Same supplier, same invoice number, different file: a resend, a re-export, or a copy of
        # the real invoice with one thing changed. Day 2 stored only the duplicate check here, which
        # threw away the bank and terms checks of exactly the document that needed them most (day 5).
        # Now the fields and every check are kept; only the invoice row is not, as it already exists.
        checks.append(invoices.Check("duplicate_invoice_number", "error",
                                     f"{inv.invoice_number} from this supplier is already on file under another file",
                                     "invoice_number"))
        with db.transaction() as tx:
            tx.execute("DELETE FROM docs.extracted_field WHERE document_id = :d", {"d": document_id})
            tx.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": document_id})
            store_fields(tx, document_id, ex)
            store_checks(tx, document_id, checks)
            finish(tx, document_id, "needs_review", ex)
            tx.execute("UPDATE docs.document SET error = :e WHERE id = :d",
                       {"e": f"invoice {inv.invoice_number} is already on file", "d": document_id})
        return {"documentId": document_id, "status": "needs_review", "checks": [c.code for c in checks]}
    return {"documentId": document_id, "status": status, "checks": [c.code for c in checks]}


def store_fields(db: Executor, document_id: int, ex: Extraction) -> None:
    for f in ex.fields:
        db.execute("""
            INSERT INTO docs.extracted_field (document_id, path, value, confidence, page, bbox, needs_review)
            VALUES (:d, :path, :value, :conf, :page, CAST(:bbox AS jsonb), :review)""",
            {"d": document_id, "path": f.path, "value": f.value,
             "conf": None if f.confidence is None else str(f.confidence),
             "page": f.page, "bbox": f.bbox.as_json() if f.bbox else None, "review": f.needs_review})


def store_checks(db: Executor, document_id: int, checks: list) -> None:
    for c in checks:
        db.execute("""
            INSERT INTO docs.document_check (document_id, code, severity, message, path)
            VALUES (:d, :code, :sev, :msg, :path)""",
            {"d": document_id, "code": c.code, "sev": c.severity, "msg": c.message, "path": c.path})


def finish(db: Executor, document_id: int, status: str, ex: Extraction) -> None:
    db.execute("""
        UPDATE docs.document SET status = :status, doc_class = :cls, blueprint = :bp,
               blueprint_confidence = :bpc, extracted_at = now(), error = NULL
        WHERE id = :d""",
        {"status": status, "cls": ex.document_class, "bp": ex.blueprint,
         "bpc": None if ex.blueprint_confidence is None else str(ex.blueprint_confidence), "d": document_id})


def _same_name(a: str, b: str) -> bool:
    norm = lambda s: "".join(ch for ch in s.lower() if ch.isalpha())
    return norm(a) == norm(b)


def checks(db: Executor, document_id: int) -> list[dict]:
    return db.execute("""
        SELECT code, severity, message, path FROM docs.document_check
        WHERE document_id = :d ORDER BY id""", {"d": document_id})
