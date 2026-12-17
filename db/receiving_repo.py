"""Store warehouse receipts once, hold them against the ASN, and raise what nobody else will see.

`save_receipt` is the idempotency rule: a receipt is keyed by the warehouse system's own id
and compared by content hash with its current version.

    same hash as the current version   -> a sighting: times_seen + 1, nothing else changes
    different hash                     -> a new version; the old one stays, marked superseded
    never seen                         -> version 1

The ASN check is recomputed from what is stored (current receipt versions, latest packing
list per PO), never from the poll that triggered it, so the verdict does not depend on the
order receipts arrive in.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

from db import packing_repo, purchasing_repo, shipments_repo
from db.executor import DatabaseError, Executor
from truemargin.receiving import asn, sku_map
from truemargin.receiving.receipt import Count, Receipt

RAISED_BY = "receiving-check"


@dataclass(frozen=True)
class Saved:
    receipt_id: int
    task_id: str
    version: int
    outcome: str        # new, duplicate, changed


# ---- receipts ----------------------------------------------------------------------------------

def _po_and_shipment(db: Executor, po_number: str) -> tuple[int | None, int | None]:
    po = db.execute("SELECT id FROM purchasing.purchase_order WHERE po_number = :p", {"p": po_number})
    if not po:
        return None, None
    ships = db.execute("SELECT shipment_id FROM logistics.shipment_po WHERE purchase_order_id = :p",
                       {"p": po[0]["id"]})
    # A PO split over two containers needs the container on the receipt (day 6); until then, link
    # the receipt to a shipment only when the PO is in exactly one.
    return po[0]["id"], ships[0]["shipment_id"] if len(ships) == 1 else None


def _counts_json(r: Receipt) -> list[dict]:
    return [{"sku": c.sku, "bin": c.bin, "batch": c.batch, "quantity": c.quantity, "supplier_sku": c.supplier_sku}
            for c in sorted(r.counts, key=lambda c: (c.sku, c.bin, c.batch, c.quantity))]


def save_receipt(db: Executor, r: Receipt, seen_at: datetime | None = None, *, _tries: int = 3) -> Saved:
    seen = seen_at or datetime.now(timezone.utc)
    h = r.content_hash
    po_id, ship_id = _po_and_shipment(db, r.po_number)
    try:
        with db.transaction() as tx:
            cur = tx.execute("""
                SELECT id, version, content_hash FROM inventory.receipt
                WHERE source = :s AND external_task_id = :t AND is_current FOR UPDATE""",
                {"s": r.source, "t": r.task_id})
            if cur and cur[0]["content_hash"] == h:
                tx.execute("""
                    UPDATE inventory.receipt SET times_seen = times_seen + 1, last_seen_at = :seen,
                           external_updated_at = coalesce(:upd, external_updated_at)
                    WHERE id = :id""", {"id": cur[0]["id"], "seen": seen, "upd": r.external_updated_at})
                return Saved(cur[0]["id"], r.task_id, cur[0]["version"], "duplicate")
            version = cur[0]["version"] + 1 if cur else 1
            if cur:
                tx.execute("UPDATE inventory.receipt SET is_current = false WHERE id = :id", {"id": cur[0]["id"]})
            rid = tx.execute("""
                INSERT INTO inventory.receipt (source, external_task_id, external_purchase_id, version, content_hash,
                    po_number, purchase_order_id, shipment_id, warehouse, received_on, external_updated_at,
                    first_seen_at, last_seen_at, counts)
                VALUES (:s, :t, :pid, :v, :h, :po, :poid, :ship, :wh, :on, :upd, :seen, :seen, CAST(:counts AS jsonb))
                RETURNING id""",
                {"s": r.source, "t": r.task_id, "pid": r.purchase_id, "v": version, "h": h, "po": r.po_number,
                 "poid": po_id, "ship": ship_id, "wh": r.warehouse, "on": r.received_on,
                 "upd": r.external_updated_at, "seen": seen, "counts": _counts_json(r)})[0]["id"]
            if cur:
                tx.execute("UPDATE inventory.receipt SET superseded_by = :new WHERE id = :old",
                           {"new": rid, "old": cur[0]["id"]})
            for ln in r.lines:
                tx.execute("""
                    INSERT INTO inventory.receipt_line (receipt_id, sku, sku_id, supplier_item_code,
                                                        received_quantity, damaged_quantity)
                    VALUES (:r, :sku, (SELECT id FROM master.sku WHERE sku = :sku), :item, :rec, :dmg)""",
                    {"r": rid, "sku": ln.sku, "item": ln.supplier_sku, "rec": ln.received, "dmg": ln.damaged})
            return Saved(rid, r.task_id, version, "changed" if cur else "new")
    except DatabaseError as e:
        if e.kind == "unique" and _tries > 1:
            # Another poll stored this version between our read and our write. Read it again.
            return save_receipt(db, r, seen_at, _tries=_tries - 1)
        raise


def _receipt(row: dict) -> Receipt:
    import json
    counts = row["counts"] if isinstance(row["counts"], list) else json.loads(row["counts"])
    return Receipt(
        source=row["source"], task_id=row["external_task_id"], purchase_id=row["external_purchase_id"],
        po_number=row["po_number"], warehouse=row["warehouse"], received_on=date.fromisoformat(str(row["received_on"])),
        counts=tuple(Count(c["sku"], int(c["quantity"]), c["bin"], c["batch"], c.get("supplier_sku", ""))
                     for c in counts))


def current_receipts(db: Executor, po_numbers: list[str]) -> list[Receipt]:
    out = []
    for po in po_numbers:
        rows = db.execute("""
            SELECT source, external_task_id, external_purchase_id, po_number, warehouse, received_on, counts
            FROM inventory.receipt WHERE po_number = :p AND is_current ORDER BY received_on, id""", {"p": po})
        out.extend(_receipt(r) for r in rows)
    return out


def receipt_history(db: Executor, po_numbers: list[str]) -> list[dict]:
    out = []
    for po in po_numbers:
        out.extend(db.execute("""
            SELECT external_task_id AS "taskId", po_number AS "poNumber", version, is_current AS "current",
                   received_on::text AS "receivedOn", times_seen AS "timesSeen", content_hash AS "contentHash"
            FROM inventory.receipt WHERE po_number = :p ORDER BY received_on, external_task_id, version""",
            {"p": po}))
    return out


# ---- purchase orders closed for receiving ------------------------------------------------------

def po_exists(db: Executor, po_number: str) -> bool:
    return bool(db.execute("SELECT 1 FROM purchasing.purchase_order WHERE po_number = :p", {"p": po_number}))


def mark_po_received(db: Executor, po_number: str) -> bool:
    """The warehouse says it has finished receiving this PO. Only moves a PO forward."""
    rows = db.execute("""
        UPDATE purchasing.purchase_order SET status = 'received'
        WHERE po_number = :p AND status IN ('issued', 'confirmed', 'shipped') RETURNING id""", {"p": po_number})
    return bool(rows)


def closed_pos(db: Executor, po_numbers: list[str]) -> set[str]:
    closed = set()
    for po in po_numbers:
        if db.execute("""SELECT 1 FROM purchasing.purchase_order
                         WHERE po_number = :p AND status IN ('received', 'closed')""", {"p": po}):
            closed.add(po)
    return closed


# ---- the ASN, and the check ---------------------------------------------------------------------

def asn_for_po(db: Executor, po_number: str) -> list[asn.AsnLine]:
    """The latest packing list for the PO, mapped to our SKUs and priced from the PO.

    No packing list yet: the PO is the only notice we have, so its lines stand in (stated and
    packed both the ordered quantity).
    """
    po = purchasing_repo.get(db, po_number)
    prices = {ln.supplier_item_code: ln.unit_price for ln in po.lines}
    found = packing_repo.latest_packing_list(db, po_number)
    if found:
        items = [(ln.item_code, ln.stated_quantity, ln.packed_quantity) for ln in found[1].lines]
    else:
        items = [(ln.supplier_item_code, ln.quantity, ln.quantity) for ln in po.lines]
    return [asn.AsnLine(po_number=po_number, supplier_code=po.supplier_code, item_code=code,
                        sku=sku_map.sku_for(po.supplier_code, code) or f"UNMAPPED:{code}",
                        stated=stated, packed=packed, unit_price=prices.get(code), incoterm=po.incoterm)
            for code, stated, packed in items]


def report(db: Executor, shipment_ref: str) -> asn.Report:
    b = shipments_repo.booking(db, shipment_ref)          # NotFound if no such shipment
    pos = list(b.po_numbers)
    lines = [ln for po in pos for ln in asn_for_po(db, po)]
    return asn.compare(b.shipment_ref, lines, current_receipts(db, pos), closed_pos(db, pos))


def refresh(db: Executor, shipment_ref: str, raised_by: str = RAISED_BY) -> tuple[asn.Report, list[str]]:
    """Recompute, replace the shipment's findings, and raise exceptions for the ones that need it.

    Returns the report and the keys of exceptions raised for the first time.
    """
    rep = report(db, shipment_ref)
    raised: list[str] = []
    suppliers = {po: _supplier_code(db, po) for po in {f.po_number for f in rep.findings}}
    with db.transaction() as tx:
        tx.execute("DELETE FROM inventory.receiving_finding WHERE shipment_ref = :s", {"s": shipment_ref})
        for f in rep.findings:
            tx.execute("""
                INSERT INTO inventory.receiving_finding (shipment_ref, po_number, sku, code, quantity, percent_bp,
                                                         amount_minor, currency, owner_role, message)
                VALUES (:s, :po, :sku, :code, :q, :bp, :amt, :cur, :owner, :msg)""",
                {"s": shipment_ref, "po": f.po_number, "sku": f.sku, "code": f.code, "q": f.quantity,
                 "bp": f.percent_bp, "amt": f.amount.minor if f.amount else None,
                 "cur": f.amount.currency if f.amount else None, "owner": f.owner_role, "msg": f.message})
            if f.raise_exception:
                key = f"receiving:{shipment_ref}:{f.po_number}:{f.sku}:{f.code}"
                row = next((r for r in rep.rows if r.po_number == f.po_number and r.sku == f.sku), None)
                evidence = {"finding": f.as_json(), "sku_row": row.as_json() if row else None,
                            "receipts": [h for h in receipt_history(tx, [f.po_number]) if h["current"]]}
                got = tx.execute("""
                    INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, supplier_code,
                                               po_number, shipment_ref, amount_minor, currency, evidence, raised_by)
                    VALUES (:key, :type, 'receiving', 'open', :owner, :title, :sup, :po, :ship, :amt, :cur,
                            CAST(:ev AS jsonb), :by)
                    ON CONFLICT (exception_key) DO UPDATE
                        SET title = EXCLUDED.title, amount_minor = EXCLUDED.amount_minor,
                            currency = EXCLUDED.currency, evidence = EXCLUDED.evidence
                        WHERE ops.exception.status = 'open'
                    RETURNING (xmax = 0) AS inserted""",
                    {"key": key, "type": f"receiving_{f.code}", "owner": f.owner_role,
                     "title": _title(f, shipment_ref), "sup": suppliers.get(f.po_number), "po": f.po_number,
                     "ship": shipment_ref, "amt": f.amount.minor if f.amount else None,
                     "cur": f.amount.currency if f.amount else None, "ev": evidence, "by": raised_by})
                if got and got[0]["inserted"]:
                    raised.append(key)
    return rep, raised


def _supplier_code(db: Executor, po_number: str) -> str | None:
    rows = db.execute("""SELECT s.code FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
                         WHERE p.po_number = :p""", {"p": po_number})
    return rows[0]["code"] if rows else None


def _title(f: asn.Finding, shipment_ref: str) -> str:
    what = {"damaged": "damaged on receipt", "short_in_transit": "missing between factory and dock",
            "not_on_asn": "received but not on the packing list", "short_packed": "packed short",
            "over": "received over"}[f.code]
    money = f" ({f.amount})" if f.amount else ""
    return f"{f.quantity} {f.sku} {what}, {shipment_ref}{money}"


def findings(db: Executor, shipment_ref: str) -> list[dict]:
    return db.execute("""
        SELECT po_number, sku, code, quantity, percent_bp, amount_minor, currency, owner_role, message
        FROM inventory.receiving_finding WHERE shipment_ref = :s ORDER BY id""", {"s": shipment_ref})


# ---- poll cursor ---------------------------------------------------------------------------------

def get_cursor(db: Executor, system: str, stream: str) -> datetime | None:
    rows = db.execute("SELECT cursor_at FROM inventory.sync_cursor WHERE system = :s AND stream = :t",
                      {"s": system, "t": stream})
    if not rows:
        return None
    v = rows[0]["cursor_at"]
    t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)     # the Data API returns UTC without an offset


def set_cursor(db: Executor, system: str, stream: str, at: datetime) -> None:
    db.execute("""
        INSERT INTO inventory.sync_cursor (system, stream, cursor_at) VALUES (:s, :t, :at)
        ON CONFLICT (system, stream) DO UPDATE SET cursor_at = EXCLUDED.cursor_at, updated_at = now()""",
        {"s": system, "t": stream, "at": at})
