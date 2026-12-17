"""Store and load purchase orders. One transaction per PO; the database re-checks the totals."""
from __future__ import annotations

from datetime import date

from db.executor import DatabaseError, Executor
from truemargin.incoterms import TitleTransfer
from truemargin.money import Money
from truemargin.purchasing import DueEvent, PaymentTermSpec, PoLine, PurchaseOrder


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def upsert_master(db: Executor, master: dict) -> None:
    """Seed suppliers, SKUs and supplier items (idempotent)."""
    with db.transaction() as tx:
        for s in master["suppliers"]:
            tx.execute("""
                INSERT INTO master.supplier (code, name, country, address, default_currency,
                                             default_incoterm, default_named_place)
                VALUES (:code, :name, :country, :address, :cur, :inc, :place)
                ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name, address = EXCLUDED.address""",
                {"code": s["code"], "name": s["name"], "country": s["country"], "address": s["address"],
                 "cur": s["default_currency"], "inc": s["default_incoterm"], "place": s["default_named_place"]})
            if s.get("bank_swift") and _has_bank_columns(tx):
                tx.execute("""
                    UPDATE master.supplier SET bank_swift = :swift, bank_account_last4 = :last4
                    WHERE code = :code""",
                    {"swift": s["bank_swift"], "last4": s["bank_account_last4"], "code": s["code"]})
        has_description = _has_column(tx, "sku", "description")
        for k in master["skus"]:
            tx.execute("""
                INSERT INTO master.sku (sku, name, base_uom) VALUES (:sku, :name, :uom)
                ON CONFLICT (sku) DO UPDATE SET name = EXCLUDED.name""",
                {"sku": k["sku"], "name": k["name"], "uom": k["base_uom"]})
            if has_description and k.get("description"):
                tx.execute("UPDATE master.sku SET description = :d WHERE sku = :sku",
                           {"d": k["description"], "sku": k["sku"]})
        for it in master["supplier_items"]:
            tx.execute("""
                INSERT INTO master.supplier_item (supplier_id, code, description, uom, units_per_uom)
                SELECT id, :code, :descr, :uom, :per FROM master.supplier WHERE code = :supplier
                ON CONFLICT (supplier_id, code) DO UPDATE SET description = EXCLUDED.description""",
                {"supplier": it["supplier"], "code": it["code"], "descr": it["description"],
                 "uom": it["uom"], "per": it["units_per_uom"]})


def _has_bank_columns(db: Executor) -> bool:
    return _has_column(db, "supplier", "bank_swift")


def _has_column(db: Executor, table: str, column: str) -> bool:
    return bool(db.execute("""
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'master' AND table_name = :t AND column_name = :c""", {"t": table, "c": column}))


def create(db: Executor, po: PurchaseOrder) -> int:
    try:
        with db.transaction() as tx:
            sup = tx.execute("SELECT id FROM master.supplier WHERE code = :c", {"c": po.supplier_code})
            if not sup:
                raise NotFound(f"supplier {po.supplier_code} is not set up")
            rows = tx.execute("""
                INSERT INTO purchasing.purchase_order (po_number, supplier_id, incoterm, named_place,
                    title_transfer, currency, total_minor, order_date, expected_ship_date, containerized, notes)
                VALUES (:po, :sup, :inc, :place, :title, :cur, :total, :od, :esd, :cont, :notes)
                RETURNING id""",
                {"po": po.po_number, "sup": sup[0]["id"], "inc": po.incoterm, "place": po.named_place,
                 "title": po.title_transfer.value, "cur": po.currency, "total": po.total.minor,
                 "od": po.order_date, "esd": po.expected_ship_date, "cont": po.containerized, "notes": po.notes})
            po_id = rows[0]["id"]
            for ln in po.lines:
                item = tx.execute("""
                    SELECT i.id FROM master.supplier_item i JOIN master.supplier s ON s.id = i.supplier_id
                    WHERE s.code = :s AND i.code = :c""", {"s": po.supplier_code, "c": ln.supplier_item_code})
                if not item:
                    raise NotFound(f"supplier item {ln.supplier_item_code} is not set up for {po.supplier_code}")
                tx.execute("""
                    INSERT INTO purchasing.po_line (po_id, line_no, supplier_item_id, description, quantity,
                                                    uom, unit_price_minor)
                    VALUES (:po, :n, :item, :d, :q, :u, :p)""",
                    {"po": po_id, "n": ln.line_no, "item": item[0]["id"], "d": ln.description,
                     "q": ln.quantity, "u": ln.uom, "p": ln.unit_price.minor})
            for inst in po.instalments():
                tx.execute("""
                    INSERT INTO purchasing.po_payment_term (po_id, seq, kind, percent_bp, amount_minor, due, net_days)
                    VALUES (:po, :seq, :k, :bp, :amt, :due, :nd)""",
                    {"po": po_id, "seq": inst.seq, "k": inst.kind, "bp": inst.percent_bp,
                     "amt": inst.amount.minor, "due": inst.due.value, "nd": inst.net_days})
            return po_id
    except DatabaseError as e:
        if e.kind == "unique":
            raise Conflict(f"{po.po_number} already exists") from e
        raise


def get(db: Executor, po_number: str) -> PurchaseOrder:
    head = db.execute("""
        SELECT p.id, p.po_number, s.code AS supplier_code, p.incoterm, p.named_place, p.title_transfer,
               p.currency, p.total_minor, p.order_date, p.expected_ship_date, p.containerized, p.notes
        FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
        WHERE p.po_number = :po""", {"po": po_number})
    if not head:
        raise NotFound(po_number)
    h = head[0]
    lines = db.execute("""
        SELECT l.line_no, i.code AS item_code, l.description, l.quantity, l.uom, l.unit_price_minor
        FROM purchasing.po_line l JOIN master.supplier_item i ON i.id = l.supplier_item_id
        WHERE l.po_id = :id ORDER BY l.line_no""", {"id": h["id"]})
    terms = db.execute("""
        SELECT kind, percent_bp, due, net_days FROM purchasing.po_payment_term
        WHERE po_id = :id ORDER BY seq""", {"id": h["id"]})
    cur = h["currency"].strip()
    po = PurchaseOrder(
        po_number=h["po_number"], supplier_code=h["supplier_code"], incoterm=h["incoterm"],
        named_place=h["named_place"], currency=cur,
        order_date=date.fromisoformat(h["order_date"]),
        expected_ship_date=date.fromisoformat(h["expected_ship_date"]) if h["expected_ship_date"] else None,
        title_transfer=TitleTransfer(h["title_transfer"]), containerized=h["containerized"], notes=h["notes"],
        lines=tuple(PoLine(r["line_no"], r["item_code"], r["description"], r["quantity"], r["uom"],
                           Money(int(r["unit_price_minor"]), cur)) for r in lines),
        terms=tuple(PaymentTermSpec(r["kind"], r["percent_bp"], DueEvent(r["due"]), r["net_days"]) for r in terms),
    )
    if po.total.minor != int(h["total_minor"]):
        raise RuntimeError(f"{po_number}: stored total differs from its lines")
    return po
