"""Store packing lists, read documents back as domain objects, and keep the cross-document checks.

Cross checks are recomputed from what is stored, never from the event that triggered them, so
the invoice and the packing list can arrive in any order, in one email or in two weeks apart,
and the verdict is the same.
"""
from __future__ import annotations

from db import documents_repo, purchasing_repo, shipments_repo
from db.executor import DatabaseError, Executor
from truemargin import crosscheck, packing
from truemargin.bda import Extraction
from truemargin.invoices import Check, CommercialInvoice, InvoiceLine
from truemargin.money import Money
from truemargin.packing import CartonRange, PackingLine, PackingList, Totals


def save_packing_list_extraction(db: Executor, document_id: int, ex: Extraction) -> dict:
    """Store every field, parse the packing list, check it on its own, and set the status."""
    parsed = packing.from_extraction(ex)
    checks = list(parsed.checks)
    pl = parsed.packing_list
    po = None
    po_id = None
    if pl and pl.po_number:
        try:
            po = purchasing_repo.get(db, pl.po_number)
            po_id = db.execute("SELECT id FROM purchasing.purchase_order WHERE po_number = :p",
                               {"p": pl.po_number})[0]["id"]
        except purchasing_repo.NotFound:
            checks.append(Check("po_not_found", "error", f"{pl.po_number} is not a PO we issued", "po_number"))
    elif pl:
        checks.append(Check("no_po_number", "error", "the packing list quotes no PO number", "po_number"))
    supplier = documents_repo._supplier(db, po, pl.seller_name) if pl else None
    if pl and po and supplier and not documents_repo._same_name(pl.seller_name, supplier["name"]):
        checks.append(Check("seller_not_po_supplier", "error",
                            f"packing list is from {pl.seller_name!r}, {po.po_number} was placed with "
                            f"{supplier['name']!r}", "seller_name"))
    if pl and po:
        ordered = {ln.supplier_item_code for ln in po.lines}
        for ln in pl.lines:
            if ln.item_code not in ordered:
                checks.append(Check("item_not_on_po", "error", f"{ln.item_code} is not on {po.po_number}",
                                    f"line_items[{ln.line_no - 1}].item_code"))

    try:
        with db.transaction() as tx:
            tx.execute("DELETE FROM docs.extracted_field WHERE document_id = :d", {"d": document_id})
            tx.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": document_id})
            tx.execute("DELETE FROM docs.packing_list WHERE document_id = :d", {"d": document_id})
            documents_repo.store_fields(tx, document_id, ex)
            if pl:
                s = pl.stated
                tx.execute("""
                    INSERT INTO docs.packing_list (document_id, supplier_id, purchase_order_id, packing_list_number,
                        packing_list_date, invoice_number, po_number, shipping_marks, stated_cartons, stated_quantity,
                        stated_net_g, stated_gross_g, stated_volume_cm3)
                    VALUES (:d, :sup, :po, :num, :dt, :inv, :pon, :marks, :ctns, :qty, :net, :gross, :vol)""",
                    {"d": document_id, "sup": supplier["id"] if supplier else None, "po": po_id, "num": pl.number,
                     "dt": pl.pl_date, "inv": pl.invoice_number, "pon": pl.po_number, "marks": pl.marks,
                     "ctns": s.cartons, "qty": s.quantity, "net": s.net_g, "gross": s.gross_g, "vol": s.volume_cm3})
                for ln in pl.lines:
                    l, w, h = ln.carton_mm or (None, None, None)
                    tx.execute("""
                        INSERT INTO docs.packing_list_line (document_id, line_no, item_code, description,
                            carton_first, carton_last, cartons, units_per_carton, stated_quantity, unit, net_g, gross_g,
                            carton_l_mm, carton_w_mm, carton_h_mm, volume_cm3)
                        VALUES (:d, :n, :code, :descr, :first, :last, :ctns, :per, :qty, :unit, :net, :gross,
                                :l, :w, :h, :vol)""",
                        {"d": document_id, "n": ln.line_no, "code": ln.item_code, "descr": ln.description,
                         "first": ln.carton_range.first if ln.carton_range else None,
                         "last": ln.carton_range.last if ln.carton_range else None,
                         "ctns": ln.cartons, "per": ln.units_per_carton, "qty": ln.stated_quantity, "unit": ln.unit,
                         "net": ln.net_g, "gross": ln.gross_g, "l": l, "w": w, "h": h, "vol": ln.volume_cm3})
            status = "needs_review" if any(c.severity == "error" for c in checks) else "extracted"
            documents_repo.store_checks(tx, document_id, checks)
            documents_repo.finish(tx, document_id, status, ex)
    except DatabaseError as e:
        if e.kind != "unique":
            raise
        documents_repo.mark(db, document_id, "needs_review", error=f"packing list {pl.number} is already on file")
        documents_repo.store_checks(db, document_id, [Check(
            "duplicate_packing_list_number", "error",
            f"{pl.number} from this supplier is already on file under another file", "packing_list_number")])
        return {"documentId": document_id, "status": "needs_review", "checks": ["duplicate_packing_list_number"]}
    return {"documentId": document_id, "status": status, "checks": [c.code for c in checks]}


# ---- documents back as domain objects ---------------------------------------------------------

def latest_invoice(db: Executor, po_number: str) -> tuple[int, CommercialInvoice] | None:
    head = db.execute("""
        SELECT i.document_id, i.invoice_number, i.po_number, i.incoterm, i.named_place, i.currency, i.total_minor,
               coalesce(s.name, '') AS seller_name
        FROM docs.commercial_invoice i LEFT JOIN master.supplier s ON s.id = i.supplier_id
        WHERE i.po_number = :p ORDER BY i.document_id DESC LIMIT 1""", {"p": po_number})
    if not head:
        return None
    h = head[0]
    cur = h["currency"].strip()
    rows = db.execute("""
        SELECT line_no, item_code, description, hs_code, origin_country, quantity, unit, unit_price_minor,
               amount_minor
        FROM docs.commercial_invoice_line WHERE document_id = :d ORDER BY line_no""", {"d": h["document_id"]})
    inv = CommercialInvoice(
        invoice_number=h["invoice_number"], invoice_date=None, po_number=h["po_number"], seller_name=h["seller_name"],
        buyer_name="", incoterm=h["incoterm"], named_place=h["named_place"], currency=cur,
        lines=tuple(InvoiceLine(r["line_no"], r["item_code"], r["description"], r["hs_code"], r["origin_country"],
                                r["quantity"], r["unit"], Money(int(r["unit_price_minor"]), cur),
                                Money(int(r["amount_minor"]), cur)) for r in rows),
        total=Money(int(h["total_minor"]), cur))
    return h["document_id"], inv


def latest_packing_list(db: Executor, po_number: str) -> tuple[int, PackingList] | None:
    head = db.execute("""
        SELECT p.document_id, p.packing_list_number, p.invoice_number, p.po_number, p.shipping_marks,
               p.stated_cartons, p.stated_quantity, p.stated_net_g, p.stated_gross_g, p.stated_volume_cm3,
               coalesce(s.name, '') AS seller_name
        FROM docs.packing_list p LEFT JOIN master.supplier s ON s.id = p.supplier_id
        WHERE p.po_number = :p ORDER BY p.document_id DESC LIMIT 1""", {"p": po_number})
    if not head:
        return None
    h = head[0]
    rows = db.execute("""
        SELECT line_no, item_code, description, carton_first, carton_last, cartons, units_per_carton,
               stated_quantity, unit, net_g, gross_g, carton_l_mm, carton_w_mm, carton_h_mm, volume_cm3
        FROM docs.packing_list_line WHERE document_id = :d ORDER BY line_no""", {"d": h["document_id"]})
    opt = lambda v: None if v is None else int(v)
    pl = PackingList(
        number=h["packing_list_number"], pl_date=None, invoice_number=h["invoice_number"], po_number=h["po_number"],
        seller_name=h["seller_name"], marks=h["shipping_marks"],
        lines=tuple(PackingLine(
            line_no=r["line_no"], item_code=r["item_code"], description=r["description"], cartons=r["cartons"],
            units_per_carton=r["units_per_carton"], stated_quantity=r["stated_quantity"], unit=r["unit"],
            net_g=int(r["net_g"]), gross_g=int(r["gross_g"]),
            carton_mm=(r["carton_l_mm"], r["carton_w_mm"], r["carton_h_mm"]) if r["carton_l_mm"] else None,
            volume_cm3=int(r["volume_cm3"]),
            carton_range=CartonRange(r["carton_first"], r["carton_last"]) if r["carton_first"] else None)
            for r in rows),
        stated=Totals(opt(h["stated_cartons"]), opt(h["stated_quantity"]), opt(h["stated_net_g"]),
                      opt(h["stated_gross_g"]), opt(h["stated_volume_cm3"])))
    return h["document_id"], pl


# ---- cross checks -------------------------------------------------------------------------------

def po_numbers_of(db: Executor, document_ids: list[int]) -> list[str]:
    if not document_ids:
        return []
    found: set[str] = set()
    for d in document_ids:
        rows = db.execute("""
            SELECT po_number FROM docs.commercial_invoice WHERE document_id = :d AND po_number <> ''
            UNION SELECT po_number FROM docs.packing_list WHERE document_id = :d AND po_number <> ''""", {"d": d})
        found.update(r["po_number"] for r in rows)
    return sorted(found)


def check_po(db: Executor, po_number: str) -> list[Check]:
    """Invoice against packing list for one PO. Nothing to say until both are in."""
    inv = latest_invoice(db, po_number)
    pl = latest_packing_list(db, po_number)
    checks = crosscheck.invoice_vs_packing_list(inv[1], pl[1]) if inv and pl else []
    replace(db, "po", po_number, checks, invoice_doc=inv[0] if inv else None, pl_doc=pl[0] if pl else None)
    return checks


def replace(db: Executor, scope: str, ref: str, checks: list[Check], *, invoice_doc: int | None = None,
            pl_doc: int | None = None) -> None:
    with db.transaction() as tx:
        tx.execute("DELETE FROM docs.cross_check WHERE scope = :s AND scope_ref = :r", {"s": scope, "r": ref})
        for c in checks:
            tx.execute("""
                INSERT INTO docs.cross_check (scope, scope_ref, code, severity, message, path,
                                              invoice_document_id, packing_list_document_id)
                VALUES (:s, :r, :code, :sev, :msg, :path, :inv, :pl)""",
                {"s": scope, "r": ref, "code": c.code, "sev": c.severity, "msg": c.message, "path": c.path,
                 "inv": invoice_doc, "pl": pl_doc})


def refresh(db: Executor, document_ids: list[int]) -> dict:
    """Re-run every cross check the given documents take part in, and store the verdicts."""
    pos = po_numbers_of(db, document_ids)
    out: dict = {"pos": {}, "shipments": {}}
    for po in pos:
        out["pos"][po] = [c.code for c in check_po(db, po)]
    for ref in shipments_repo.refs_for_pos(db, pos):
        report = shipments_repo.load_report(db, ref)
        replace(db, "shipment", ref, list(report.checks))
        out["shipments"][ref] = [c.code for c in report.checks]
    return out


def cross_checks(db: Executor, scope: str, ref: str) -> list[dict]:
    return db.execute("""
        SELECT code, severity, message, path FROM docs.cross_check
        WHERE scope = :s AND scope_ref = :r ORDER BY id""", {"s": scope, "r": ref})
