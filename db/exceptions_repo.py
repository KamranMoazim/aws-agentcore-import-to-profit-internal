"""Store exceptions, raise them from the checks of days 2 and 3, and apply what people do to them.

Every stage raises exceptions the same way: `raise_exception` with a key that says what makes it
the same exception next time. Raising twice is a no-op, so a check that runs again (a document
re-extracted, a shipment re-checked) never makes a second row. A closed exception stays closed;
if its check fires again after it was resolved, an event says so and the controller decides
whether to reopen.

`sync_from_checks` turns the document and cross-document checks into exceptions, one per decision:
all the booking differences for a shipment are one exception, not three, because one email to the
forwarder settles them.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from db.executor import Executor
from truemargin.exceptions import aging, lifecycle, taxonomy


class NotFound(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row(r: dict) -> dict:
    """Normalize a row from either backend: timestamps to aware datetimes, jsonb to dicts."""
    out = dict(r)
    for k in ("raised_at", "due_at", "waiting_since", "resolved_at", "updated_at", "at"):
        if out.get(k):
            out[k] = aging.as_utc(out[k])
    for k in ("evidence", "details"):
        if isinstance(out.get(k), str):
            out[k] = json.loads(out[k])
    return out


def raise_exception(db: Executor, *, key: str, type: str, title: str, detail: str = "",
                    source_code: str | None = None, supplier_code: str | None = None,
                    po_number: str | None = None, shipment_ref: str | None = None,
                    document_id: int | None = None, path: str | None = None,
                    amount_minor: int | None = None, currency: str | None = None,
                    evidence: dict | None = None, raised_by: str = "system",
                    now: datetime | None = None) -> tuple[int, bool]:
    """Raise an exception once. Returns (id, created)."""
    now = now or _now()
    t = taxonomy.get(type)
    with db.transaction() as tx:
        rows = tx.execute("""
            INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, detail, source_code,
                raised_by, supplier_code, po_number, shipment_ref, document_id, path, amount_minor, currency,
                evidence, raised_at, due_at, updated_at)
            VALUES (:key, :type, :stage, 'open', :owner, :title, :detail, :src, :by, :sup, :po, :shp, :doc, :path,
                :amt, :cur, CAST(:ev AS jsonb), :now, :due, :now)
            ON CONFLICT (exception_key) DO NOTHING
            RETURNING id""",
            {"key": key, "type": t.code, "stage": t.stage, "owner": t.owner, "title": title, "detail": detail,
             "src": source_code, "by": raised_by, "sup": supplier_code, "po": po_number, "shp": shipment_ref,
             "doc": document_id, "path": path, "amt": amount_minor, "cur": currency,
             "ev": json.dumps(evidence or {}), "now": now, "due": aging.due_at(now, t.sla_hours)})
        if rows:
            _event(tx, rows[0]["id"], lifecycle.Actor(raised_by, "system"), "raise", None, "open", now,
                   note=title, details={"source": source_code} if source_code else {})
            return rows[0]["id"], True
        existing = tx.execute("SELECT id, status FROM ops.exception WHERE exception_key = :k", {"k": key})[0]
        return existing["id"], False


def _event(db: Executor, exception_id: int, actor: lifecycle.Actor, action: str, frm: str | None, to: str | None,
           at: datetime, *, note: str = "", resolution: str | None = None, details: dict | None = None) -> None:
    db.execute("""
        INSERT INTO ops.exception_event (exception_id, at, actor, actor_kind, actor_roles, action, from_status,
            to_status, note, resolution, details)
        VALUES (:e, :at, :actor, :kind, CAST(:roles AS text[]), :action, :frm, :to, :note, :res, CAST(:det AS jsonb))""",
        {"e": exception_id, "at": at, "actor": actor.id, "kind": actor.kind,
         "roles": "{" + ",".join(actor.roles) + "}", "action": action, "frm": frm, "to": to, "note": note,
         "res": resolution, "det": json.dumps(details or {})})


def get(db: Executor, exception_id: int) -> dict:
    rows = db.execute("SELECT * FROM ops.exception WHERE id = :i", {"i": exception_id})
    if not rows:
        raise NotFound(f"exception {exception_id} not found")
    return _row(rows[0])


def events(db: Executor, exception_id: int) -> list[dict]:
    return [_row(r) for r in db.execute(
        "SELECT * FROM ops.exception_event WHERE exception_id = :i ORDER BY id", {"i": exception_id})]


def act(db: Executor, exception_id: int, ev: lifecycle.Event, actor: lifecycle.Actor,
        now: datetime | None = None) -> dict:
    """Apply one event under a row lock. Raises lifecycle.Refused or NotFound."""
    now = now or _now()
    with db.transaction() as tx:
        rows = tx.execute("SELECT * FROM ops.exception WHERE id = :i FOR UPDATE", {"i": exception_id})
        if not rows:
            raise NotFound(f"exception {exception_id} not found")
        row = _row(rows[0])
        lifecycle.check(row, ev, actor)
        changes = lifecycle.apply(row, ev, actor, now)
        if changes:
            sets = ", ".join(f"{k} = :{k}" for k in changes)
            tx.execute(f"UPDATE ops.exception SET {sets}, updated_at = :now_ WHERE id = :id_",
                       {**changes, "now_": now, "id_": exception_id})
        details = dict(ev.details)
        if ev.waiting_on:
            details["waiting_on"] = ev.waiting_on
        if ev.owner_role:
            details["owner_role"] = ev.owner_role
        _event(tx, exception_id, actor, ev.action, row["status"], changes.get("status", row["status"]), now,
               note=ev.note, resolution=ev.resolution or None, details=details)
        return get(tx, exception_id)


def list_inbox(db: Executor, *, roles: tuple[str, ...] | None = None, include_closed: bool = False,
               now: datetime | None = None, po_number: str | None = None,
               shipment_ref: str | None = None) -> list[dict]:
    """The inbox: views ordered breached, severity, money, age. `roles` limits it to what those roles own."""
    now = now or _now()
    where, p = [], {}
    if not include_closed:
        where.append("status NOT IN ('resolved', 'dismissed')")
    if roles is not None and "controller" not in roles:
        where.append("owner_role = ANY(CAST(:roles AS text[]))")
        p["roles"] = "{" + ",".join(roles) + "}"
    if po_number:
        where.append("po_number = :po")
        p["po"] = po_number
    if shipment_ref:
        where.append("shipment_ref = :shp")
        p["shp"] = shipment_ref
    sql = "SELECT * FROM ops.exception" + (" WHERE " + " AND ".join(where) if where else "")
    views = [lifecycle.view(_row(r), now) for r in db.execute(sql, p)]
    return sorted(views, key=lifecycle.inbox_order)


def aging_summary(db: Executor, now: datetime | None = None) -> dict:
    """Counts by owner and bucket, breaches, and the oldest open item: what the aging Lambda publishes."""
    views = list_inbox(db, now=now)
    out: dict = {"open": len(views), "breached": 0, "byOwner": {}, "oldestSeconds": 0}
    for v in views:
        o = out["byOwner"].setdefault(v["owner"], {"open": 0, "breached": 0,
                                                   **{b: 0 for b, _ in aging.BUCKETS}})
        o["open"] += 1
        o[v["bucket"]] += 1
        if v["breached"]:
            o["breached"] += 1
            out["breached"] += 1
        out["oldestSeconds"] = max(out["oldestSeconds"], v["ageSeconds"])
    return out


# ---- from the checks of days 2 and 3 -------------------------------------------------------------

def _json(value):
    """jsonb arrives as text through the Data API and as Python objects through psycopg."""
    return json.loads(value) if isinstance(value, str) else value


def _doc_context(db: Executor, document_id: int) -> dict:
    rows = db.execute("""
        SELECT d.id, d.file_name, d.doc_class,
               COALESCE(ci.po_number, pl.po_number) AS po_number,
               COALESCE(ci.invoice_number, pl.packing_list_number) AS doc_number,
               s.code AS supplier_code, ci.currency, ci.total_minor
        FROM docs.document d
        LEFT JOIN docs.commercial_invoice ci ON ci.document_id = d.id
        LEFT JOIN docs.packing_list pl ON pl.document_id = d.id
        LEFT JOIN master.supplier s ON s.id = COALESCE(ci.supplier_id, pl.supplier_id)
        WHERE d.id = :d""", {"d": document_id})
    return rows[0] if rows else {"id": document_id}


def _po_context(db: Executor, po_number: str) -> dict:
    rows = db.execute("""
        SELECT o.po_number, o.currency, s.code AS supplier_code,
               (SELECT min(sp.shipment_id) FROM logistics.shipment_po sp WHERE sp.purchase_order_id = o.id) AS shp_id
        FROM purchasing.purchase_order o JOIN master.supplier s ON s.id = o.supplier_id
        WHERE o.po_number = :p""", {"p": po_number})
    if not rows:
        return {"po_number": po_number}
    r = rows[0]
    if r.get("shp_id"):
        r["shipment_ref"] = db.execute("SELECT shipment_ref FROM logistics.shipment WHERE id = :i",
                                       {"i": r["shp_id"]})[0]["shipment_ref"]
    return r


def _billed_not_packed(db: Executor, invoice_document_id: int, packing_list_document_id: int) -> int:
    """Money billed for units the packing list does not show, in the invoice's minor units."""
    rows = db.execute("""
        SELECT COALESCE(sum(GREATEST(il.quantity - COALESCE(pk.packed, 0), 0) * il.unit_price_minor), 0) AS amt
        FROM docs.commercial_invoice_line il
        LEFT JOIN (SELECT item_code, sum(packed_quantity) AS packed FROM docs.packing_list_line
                   WHERE document_id = :pl GROUP BY item_code) pk ON pk.item_code = il.item_code
        WHERE il.document_id = :inv""", {"inv": invoice_document_id, "pl": packing_list_document_id})
    return int(rows[0]["amt"])


def _covered_by_rules(db: Executor, groups: dict[str, dict]) -> set[str]:
    """Keys of the check groups whose document, PO or shipment day 5's rules already raised."""
    docs, scopes = set(), set()
    for r in db.execute("SELECT DISTINCT document_id, exception_key FROM ops.exception WHERE raised_by = 'rules'"):
        if r["document_id"] is not None:
            docs.add(r["document_id"])
        if r["exception_key"].startswith(("po:", "shipment:")):
            scopes.add(r["exception_key"].rsplit(":", 1)[0])
    out = set()
    for key, g in groups.items():
        if "document_id" in g:
            hit = g["document_id"] in docs
        elif "item" in g:
            hit = g["item"]["document_id"] in docs
        else:
            hit = f"{g['scope']}:{g['ref']}" in scopes
        if hit:
            out.add(key)
    return out


def sync_from_checks(db: Executor, now: datetime | None = None) -> dict:
    """Raise an exception for every check that needs a decision. Safe to run any number of times."""
    now = now or _now()
    groups: dict[str, dict] = {}

    for c in db.execute("SELECT document_id, code, severity, message, path FROM docs.document_check ORDER BY id"):
        t = taxonomy.for_check(c["code"], c["severity"])
        if t is None:
            continue
        key = f"check:doc:{c['document_id']}:{t.code}"
        g = groups.setdefault(key, {"type": t, "document_id": c["document_id"], "checks": []})
        g["checks"].append(c)

    # Documents the pipeline gave up on before any check could run (no blueprint matched, BDA failed).
    for d in db.execute("""SELECT id, status, error FROM docs.document d
                           WHERE status IN ('needs_review', 'failed') AND error IS NOT NULL
                             AND NOT EXISTS (SELECT 1 FROM docs.document_check c WHERE c.document_id = d.id)"""):
        code = "extraction_failed" if d["status"] == "failed" else "document_error"
        t = taxonomy.for_check(code)
        groups.setdefault(f"check:doc:{d['id']}:{t.code}", {"type": t, "document_id": d["id"], "checks": []})[
            "checks"].append({"code": code, "severity": "error", "message": d["error"], "path": None})

    for c in db.execute("""SELECT scope, scope_ref, code, severity, message, path, invoice_document_id,
                                  packing_list_document_id FROM docs.cross_check ORDER BY id"""):
        t = taxonomy.for_check(c["code"], c["severity"])
        if t is None:
            continue
        key = f"check:{c['scope']}:{c['scope_ref']}:{t.code}"
        g = groups.setdefault(key, {"type": t, "scope": c["scope"], "ref": c["scope_ref"], "checks": []})
        g["checks"].append(c)

    # Day 4: supplier lines the matcher could not use. One exception per supplier item, because a
    # person confirms the mapping once and every open line of that item is settled by it.
    t = taxonomy.BY_CODE["sku_match_needed"]
    for m in db.execute("""
            SELECT m.supplier_item_id, m.document_id, m.source_ref, m.line_no, m.status, m.suggestions, m.checks,
                   si.code AS item_code, s.code AS supplier_code
            FROM master.item_match m
            JOIN master.supplier_item si ON si.id = m.supplier_item_id
            JOIN master.supplier s ON s.id = si.supplier_id
            WHERE NOT m.usable ORDER BY m.id"""):
        g = groups.setdefault(f"check:item:{m['supplier_item_id']}:{t.code}",
                              {"type": t, "item": m, "checks": []})
        if m["document_id"] is not None:
            g["item"] = m
        found = _json(m["checks"]) or [{"code": "item_not_confirmed", "severity": "warning",
                                         "message": f"{m['item_code']} is {m['status']}: a person confirms the SKU once"}]
        for c in found:
            c = {"code": c.get("code"), "severity": c.get("severity"), "message": c.get("message"),
                 "path": f"{m['source_ref']} line {m['line_no']}"}
            if c not in g["checks"]:
                g["checks"].append(c)

    # Day 5's rule engine (db/flags_repo.py) raises the checks of every document the pipeline runs
    # through it, as its own finer types. Raising them again here would put each decision in the inbox
    # twice, so this sync only covers what day 5 has not seen (documents from before it ran).
    skipped = _covered_by_rules(db, groups)

    created, existing = [], []
    for key, g in groups.items():
        if key in skipped:
            continue
        t: taxonomy.ExceptionType = g["type"]
        checks = g["checks"]
        fields: dict = {}
        if "document_id" in g:
            ctx = _doc_context(db, g["document_id"])
            fields.update(document_id=g["document_id"], supplier_code=ctx.get("supplier_code"),
                          po_number=ctx.get("po_number") or None)
            where = ctx.get("doc_number") or ctx.get("file_name") or f"document {g['document_id']}"
            if t.code == "vendor_bank_change":
                fields.update(amount_minor=ctx.get("total_minor"), currency=ctx.get("currency"))
        elif "item" in g:
            m = g["item"]
            fields.update(supplier_code=m["supplier_code"], document_id=m["document_id"])
            if m["document_id"] is not None:
                fields.update(po_number=_doc_context(db, m["document_id"]).get("po_number") or None)
            where = m["item_code"]
            top = (_json(m["suggestions"]) or [{}])[0]
            if top.get("sku"):
                checks = checks + [{"code": "item_not_confirmed", "severity": "warning", "path": None,
                                    "message": f"first suggestion: {top['sku']}"}]
        elif g["scope"] == "po":
            ctx = _po_context(db, g["ref"])
            fields.update(po_number=g["ref"], supplier_code=ctx.get("supplier_code"),
                          shipment_ref=ctx.get("shipment_ref"))
            where = g["ref"]
            first = checks[0]
            if t.code == "invoice_vs_packing_list" and first.get("invoice_document_id") \
                    and first.get("packing_list_document_id"):
                fields.update(amount_minor=_billed_not_packed(db, first["invoice_document_id"],
                                                              first["packing_list_document_id"]),
                              currency=ctx.get("currency"), document_id=first["invoice_document_id"])
        else:
            fields.update(shipment_ref=g["ref"])
            where = g["ref"]
        title = f"{where}: {t.title.lower()}"
        detail = "\n".join(c["message"] for c in checks)
        evidence = {"checks": [{k: c.get(k) for k in ("code", "severity", "message", "path",
                                                      "invoice_document_id", "packing_list_document_id")
                                if c.get(k) is not None} for c in checks]}
        ex_id, made = raise_exception(db, key=key, type=t.code, title=title, detail=detail,
                                      source_code=checks[0]["code"], path=checks[0].get("path"),
                                      evidence=evidence, now=now, **fields)
        (created if made else existing).append(ex_id)

    # Rows days 11 and 17 inserted straight into the table: give them their due time and a first event.
    adopted = []
    # Rows earlier days insert themselves (days 6, 11, 17) have no due time and no history yet. Give them
    # both, and the owner and stage the taxonomy names when the raised ones are not ours.
    for r in db.execute("""SELECT id, type, title, raised_at, raised_by, status, stage,
                                  evidence ? 'raised_owner' AS owner_unknown FROM ops.exception e
                           WHERE due_at IS NULL OR NOT EXISTS
                               (SELECT 1 FROM ops.exception_event v WHERE v.exception_id = e.id)"""):
        r = _row(r)
        with db.transaction() as tx:
            t = taxonomy.get(r["type"])
            tx.execute("""UPDATE ops.exception SET due_at = COALESCE(due_at, :due),
                              owner_role = CASE WHEN :fix_owner THEN :owner ELSE owner_role END,
                              stage = CASE WHEN stage = ANY(CAST(:stages AS text[])) THEN stage ELSE :stage END
                          WHERE id = :i""",
                       {"i": r["id"], "due": lifecycle.due_of(r), "fix_owner": bool(r["owner_unknown"]),
                        "owner": t.owner, "stage": t.stage, "stages": "{" + ",".join(taxonomy.STAGES) + "}"})
            if not tx.execute("SELECT 1 FROM ops.exception_event WHERE exception_id = :i", {"i": r["id"]}):
                _event(tx, r["id"], lifecycle.Actor(r["raised_by"], "system"), "raise", None, r["status"],
                       aging.as_utc(r["raised_at"]), note=r["title"])
        adopted.append(r["id"])

    # Open exceptions whose checks no longer fire: say so once, and let a person close them.
    cleared = []
    for r in db.execute("""SELECT id, exception_key FROM ops.exception
                           WHERE exception_key LIKE 'check:%' AND status NOT IN ('resolved', 'dismissed')"""):
        if r["exception_key"] in groups:
            continue
        said = db.execute("""SELECT 1 FROM ops.exception_event WHERE exception_id = :i AND action = 'comment'
                             AND details->>'cleared' = 'true'""", {"i": r["id"]})
        if not said:
            _event(db, r["id"], lifecycle.Actor("system:checks", "system"), "comment", None, None, now,
                   note="The check that raised this no longer fires. Confirm and close it.",
                   details={"cleared": True})
        cleared.append(r["id"])
    return {"created": created, "existing": existing, "cleared": cleared, "adopted": adopted}


def seed(db: Executor, entries: list[dict], now: datetime | None = None) -> list[int]:
    """Raise exceptions from a list (tests/fixtures/example/exceptions_planned.json): the stand-in for
    stages that are not built yet. Each one says which day will raise it for real."""
    ids = []
    for e in entries:
        ex_id, _ = raise_exception(
            db, key=e["key"], type=e["type"], title=e["title"], detail=e.get("detail", ""),
            supplier_code=e.get("supplier_code"), po_number=e.get("po_number"), shipment_ref=e.get("shipment_ref"),
            amount_minor=e.get("amount_minor"), currency=e.get("currency"),
            evidence={"seeded": True, "raised_for_real_on_day": e["day"]}, raised_by=f"seed:day{e['day']:02d}",
            now=now)
        ids.append(ex_id)
    return ids
