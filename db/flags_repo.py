"""Store the rule engine's flags as ops.exception rows.

`raise_for_documents` is the workflow's RaiseFlags step: for every document the run touched it
reads the stored checks (docs.document_check), the cross checks of the POs and shipments those
documents belong to (docs.cross_check), and the item matches (master.item_match), asks
truemargin.flags what they mean, and upserts one row per exception key.

Re-running is safe: the key is stable, so the same failed check updates its row instead of adding
one. Only rows that are new (or were cleared by the rules and failed again) come back as
`raised`, which is what the Lambda puts on EventBridge, so a resend does not page anyone twice.

When a later document no longer fails a check, its exception is closed as cleared, unless the type
is a hard rule (bank details, instructions in a document): those stay open until a person closes
them, because "the next invoice had the right bank" is exactly what a fraudster would send next.
Rows raised or resolved by a person, or that a person has started working on (waiting, proposed,
awaiting approval), are never closed here.

Day 21's queue reads the same rows: each gets its due time from the taxonomy (truemargin/exceptions,
which maps these finer types to its own) and every raise, clear and reopen is written to
ops.exception_event, so the history shows what the rules did as well as what people did.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from db.executor import Executor
from truemargin import flags, invoices
from truemargin.exceptions import aging, taxonomy
from truemargin.money import Money

CLEARED = "cleared_by_recheck"      # a resolution in day 21's taxonomy that needs no fields
ACTOR = "system:rules"


def _event(db: Executor, exception_id: int, action: str, frm: str | None, to: str, note: str,
           resolution: str | None = None) -> None:
    db.execute("""
        INSERT INTO ops.exception_event (exception_id, actor, actor_kind, action, from_status, to_status, note,
                                         resolution)
        VALUES (:e, :actor, 'system', :action, :frm, :to, :note, :res)""",
        {"e": exception_id, "actor": ACTOR, "action": action, "frm": frm, "to": to, "note": note,
         "res": resolution})


def _context(db: Executor, document_id: int) -> flags.DocumentContext:
    inv = db.execute("""
        SELECT ci.invoice_number, ci.po_number, ci.currency, ci.total_minor, ci.balance_minor, s.code AS supplier_code
        FROM docs.commercial_invoice ci LEFT JOIN master.supplier s ON s.id = ci.supplier_id
        WHERE ci.document_id = :d""", {"d": document_id})
    if inv:
        row = inv[0]
        lines = tuple(flags.Line(r["item_code"], r["quantity"], r["unit_price_minor"]) for r in db.execute("""
            SELECT item_code, quantity, unit_price_minor FROM docs.commercial_invoice_line
            WHERE document_id = :d ORDER BY line_no""", {"d": document_id}))
        ctx = dict(invoice_number=row["invoice_number"], po_number=row["po_number"] or None,
                   currency=row["currency"], total_minor=row["total_minor"], balance_minor=row["balance_minor"],
                   supplier_code=row["supplier_code"], lines=lines)
    else:
        ctx = _context_from_fields(db, document_id)
    po_number = ctx.get("po_number")
    if po_number:
        po = db.execute("""
            SELECT s.code AS supplier_code FROM purchasing.purchase_order po
            JOIN master.supplier s ON s.id = po.supplier_id WHERE po.po_number = :p""", {"p": po_number})
        if po:
            ctx["supplier_code"] = ctx.get("supplier_code") or po[0]["supplier_code"]
            ctx["po_lines"] = tuple(flags.PoLine(r["code"], r["quantity"], r["unit_price_minor"]) for r in db.execute("""
                SELECT si.code, pl.quantity, pl.unit_price_minor FROM purchasing.po_line pl
                JOIN purchasing.purchase_order po ON po.id = pl.po_id
                JOIN master.supplier_item si ON si.id = pl.supplier_item_id
                WHERE po.po_number = :p ORDER BY pl.line_no""", {"p": po_number}))
        ship = db.execute("""
            SELECT s.shipment_ref FROM logistics.shipment s
            JOIN logistics.shipment_po sp ON sp.shipment_id = s.id
            JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
            WHERE po.po_number = :p ORDER BY s.id LIMIT 1""", {"p": po_number})
        if ship:
            ctx["shipment_ref"] = ship[0]["shipment_ref"]
    return flags.DocumentContext(document_id=document_id, **ctx)


def _context_from_fields(db: Executor, document_id: int) -> dict:
    """A document with no invoice row (a duplicate number, or unreadable): use what BDA read."""
    fields = {r["path"]: r["value"] for r in db.execute(
        "SELECT path, value FROM docs.extracted_field WHERE document_id = :d", {"d": document_id})}
    ctx: dict = {"invoice_number": fields.get("invoice_number"),
                 "po_number": (fields.get("po_number") or "").strip().upper() or None}
    cur = invoices.parse_currency(fields.get("currency"))
    if cur:
        ctx["currency"] = cur
        for name, path in (("total_minor", "total_amount"), ("balance_minor", "balance_due")):
            try:
                amt = invoices.parse_amount(fields.get(path))
            except ValueError:
                amt = None
            if amt is not None:
                ctx[name] = Money.of(amt, cur).minor
    return ctx


def _checks(rows: list[dict]) -> list[flags.CheckRow]:
    return [flags.CheckRow(r["code"], r["severity"], r["message"], r.get("path")) for r in rows]


def flags_for_documents(db: Executor, document_ids: list[int]) -> tuple[list[flags.Flag], list[str]]:
    """Everything the rules say about these documents, and the key prefixes that were evaluated."""
    out: list[flags.Flag] = []
    prefixes: list[str] = []
    pos: dict[str, flags.DocumentContext] = {}
    for doc in sorted(set(document_ids)):
        ctx = _context(db, doc)
        out.extend(flags.for_document(ctx, _checks(db.execute(
            "SELECT code, severity, message, path FROM docs.document_check WHERE document_id = :d ORDER BY id",
            {"d": doc}))))
        out.extend(flags.for_unmatched_items(ctx, db.execute(
            "SELECT line_no, status, description FROM master.item_match WHERE document_id = :d ORDER BY line_no",
            {"d": doc})))
        prefixes.append(f"doc:{doc}:")
        if ctx.po_number:
            pos.setdefault(ctx.po_number, ctx)
    for po_number, ctx in sorted(pos.items()):
        out.extend(flags.for_scope("po", po_number, _checks(db.execute(
            "SELECT code, severity, message, path FROM docs.cross_check WHERE scope = 'po' AND scope_ref = :r ORDER BY id",
            {"r": po_number})), supplier_code=ctx.supplier_code, po_number=po_number, shipment_ref=ctx.shipment_ref))
        prefixes.append(f"po:{po_number}:")
    for ref in sorted({c.shipment_ref for c in pos.values() if c.shipment_ref}):
        out.extend(flags.for_scope("shipment", ref, _checks(db.execute(
            "SELECT code, severity, message, path FROM docs.cross_check WHERE scope = 'shipment' AND scope_ref = :r "
            "ORDER BY id", {"r": ref})), shipment_ref=ref))
        prefixes.append(f"shipment:{ref}:")
    return out, prefixes


def upsert(db: Executor, flag: flags.Flag, now: datetime | None = None) -> bool:
    """Insert or refresh one exception. True when it is new, or was cleared by the rules and is back."""
    now = now or datetime.now(timezone.utc)
    due = aging.due_at(now, taxonomy.get(flag.type).sla_hours)
    rows = db.execute("""
        INSERT INTO ops.exception AS e (exception_key, type, stage, status, owner_role, title, supplier_code,
                                        po_number, shipment_ref, document_id, amount_minor, currency, evidence,
                                        raised_by, raised_at, due_at, updated_at)
        VALUES (:key, :type, :stage, 'open', :owner, :title, :supplier, :po, :shipment, :doc, :amount, :currency,
                CAST(:evidence AS jsonb), :raised_by, :now, :due, :now)
        ON CONFLICT (exception_key) DO UPDATE SET
            evidence = EXCLUDED.evidence, amount_minor = EXCLUDED.amount_minor, title = EXCLUDED.title,
            updated_at = EXCLUDED.updated_at,
            status = CASE WHEN e.resolution = :cleared THEN 'open' ELSE e.status END,
            resolved_at = CASE WHEN e.resolution = :cleared THEN NULL ELSE e.resolved_at END,
            resolved_by = CASE WHEN e.resolution = :cleared THEN NULL ELSE e.resolved_by END,
            due_at = CASE WHEN e.resolution = :cleared THEN EXCLUDED.due_at ELSE e.due_at END,
            resolution = CASE WHEN e.resolution = :cleared THEN NULL ELSE e.resolution END,
            raised_at = CASE WHEN e.resolution = :cleared THEN EXCLUDED.raised_at ELSE e.raised_at END
        WHERE e.raised_by = :raised_by
        RETURNING id, (xmax = 0) AS inserted, raised_at = :now AS reraised""",
        {**{k: v for k, v in flag.row().items()}, "evidence": json.dumps(flag.evidence, sort_keys=True),
         "cleared": CLEARED, "now": now, "due": due})
    if not rows:
        return False
    r = rows[0]
    if r["inserted"]:
        _event(db, r["id"], "raise", None, "open", flag.title)
    elif r["reraised"]:
        _event(db, r["id"], "reopen", "resolved", "open", "The check fails again on the latest documents.")
    return bool(r["inserted"] or r["reraised"])


def clear_stale(db: Executor, prefixes: list[str], keep: set[str]) -> list[str]:
    """Close rule-raised exceptions under these prefixes that the latest checks no longer support."""
    cleared: list[str] = []
    for prefix in prefixes:
        rows = db.execute("""
            SELECT id, exception_key, type FROM ops.exception
            WHERE exception_key LIKE :p AND status = 'open' AND raised_by = :rb""",
            {"p": prefix.replace("%", r"\%").replace("_", r"\_") + "%", "rb": flags.RAISED_BY})
        for r in rows:
            if r["exception_key"] in keep or not flags.may_clear(r["type"]):
                continue
            done = db.execute("""
                UPDATE ops.exception SET status = 'resolved', resolved_at = now(), resolved_by = :actor,
                       resolution = :why, updated_at = now()
                WHERE id = :i AND status = 'open' RETURNING id""",
                {"i": r["id"], "why": CLEARED, "actor": ACTOR})
            if done:
                _event(db, r["id"], "resolve", "open", "resolved",
                       "The latest documents no longer fail this check.", CLEARED)
                cleared.append(r["exception_key"])
    return cleared


def raise_for_documents(db: Executor, document_ids: list[int]) -> dict:
    """The RaiseFlags step. Returns the flags that are new (for EventBridge) and what was cleared."""
    found, prefixes = flags_for_documents(db, document_ids)
    raised: list[flags.Flag] = []
    with db.transaction() as tx:
        for f in found:
            if upsert(tx, f):
                raised.append(f)
        cleared = clear_stale(tx, prefixes, {f.exception_key for f in found})
    return {"raised": raised, "open": [f.exception_key for f in found], "cleared": cleared}


def open_for_document(db: Executor, document_id: int) -> list[dict]:
    return db.execute("""
        SELECT exception_key, type, status, owner_role, title, amount_minor, currency, evidence
        FROM ops.exception WHERE document_id = :d AND resolved_at IS NULL ORDER BY id""", {"d": document_id})


def get(db: Executor, key: str) -> dict | None:
    rows = db.execute("SELECT * FROM ops.exception WHERE exception_key = :k", {"k": key})
    return rows[0] if rows else None
