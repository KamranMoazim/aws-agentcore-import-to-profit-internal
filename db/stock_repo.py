"""The warehouse's count against the book, recounts, and reorder points (day 15).

    save_snapshot   store one Cin7 stock read for a business day, once (by content hash)
    first_look      tonight's count against the book: differences stay pending
    confirm         an earlier count against the book as it stands now: what is still different
                    is raised to ops (type stock_difference), what went away was timing
    nightly         both, for the scheduled run
    record_count    a person's recount: the adjustment at the average (day 14) and the exception closed
    shrink          what recounts wrote off, against the stock it came out of
    reorder_view    reorder point from measured lead times and weekly demand, with a suggestion
    reconciliation  what GET /inventory/reconciliation/{date} returns

The book is day 14's inventory.sku_cost, read as of the end of the business day with
inventory.book_as_of. Nothing here writes the book except record_count, through
wac_repo.adjust (inventory.apply_movement, kind 'adjustment').

Stand-ins until other days land: supplier items map to SKUs through day 4's confirmed mapping or
truemargin/receiving/sku_map.py; demand comes from day 19's sales tables where they have the
weeks, otherwise from inventory.demand_week (the pre-TrueMargin backfill); lead times before
TrueMargin come from inventory.lead_time_history.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from db import exceptions_repo, wac_repo
from db.executor import Executor
from db.purchasing_repo import NotFound
from integrations.cin7 import stock as cin7_stock
from truemargin.exceptions import lifecycle
from truemargin.inventory import lead_time, reconcile, reorder
from truemargin.inventory.reconcile import Book, Line
from truemargin.inventory.stock import StockLevel
from truemargin.inventory.wac import share_half_even
from truemargin.money import Money

BY = "system:stock-recon"
USD = "USD"
EXCEPTION_TYPE = "stock_difference"
CLOSED = ("resolved", "dismissed")
HISTORY_WEEKS = 13


class Refused(ValueError):
    pass


def _j(v):
    return json.loads(v) if isinstance(v, str) else v


def _d(v) -> date | None:
    return None if v is None else date.fromisoformat(str(v)[:10])


def _usd(minor: int) -> str:
    return str(Money(int(minor), USD).as_decimal())


# ---------------------------------------------------------------- snapshots

def save_snapshot(db: Executor, levels: list[StockLevel], taken_at: datetime, *, locations: list[str] | tuple[str, ...],
                  system: str = "cin7", by: str = BY) -> dict:
    day = cin7_stock.business_date(taken_at)
    h = cin7_stock.content_hash(levels)
    found = db.execute("""SELECT id FROM inventory.stock_snapshot
                          WHERE system = :s AND business_date = :d AND content_hash = :h""",
                       {"s": system, "d": day, "h": h})
    if found:
        return {"snapshotId": int(found[0]["id"]), "businessDate": day.isoformat(), "outcome": "replayed"}
    with db.transaction() as tx:
        sid = int(tx.execute("""
            INSERT INTO inventory.stock_snapshot (system, business_date, taken_at, content_hash, locations, line_count,
                                                  recorded_by)
            VALUES (:s, :d, :t, :h, CAST(:locs AS text[]), :n, :by) RETURNING id""",
            {"s": system, "d": day, "t": taken_at, "h": h, "n": len(levels), "by": by,
             "locs": "{" + ",".join('"' + loc.replace('"', '') + '"' for loc in locations) + "}"})[0]["id"])
        for s in levels:
            tx.execute("""
                INSERT INTO inventory.stock_snapshot_line (snapshot_id, sku, location, bin, on_hand, allocated, available,
                                                           on_order, in_transit, damage_bin)
                VALUES (:id, :sku, :loc, :bin, :oh, :al, :av, :oo, :it, :dmg)""",
                {"id": sid, "sku": s.sku, "loc": s.location, "bin": s.bin, "oh": s.on_hand, "al": s.allocated,
                 "av": s.available, "oo": s.on_order, "it": s.in_transit, "dmg": reconcile.is_damage_bin(s.bin)})
    return {"snapshotId": sid, "businessDate": day.isoformat(), "outcome": "stored"}


def _snapshot(db: Executor, snapshot_id: int) -> tuple[dict, list[StockLevel]]:
    head = db.execute("SELECT * FROM inventory.stock_snapshot WHERE id = :i", {"i": snapshot_id})
    if not head:
        raise NotFound(f"snapshot {snapshot_id}")
    rows = db.execute("SELECT * FROM inventory.stock_snapshot_line WHERE snapshot_id = :i ORDER BY sku, location, bin",
                      {"i": snapshot_id})
    return head[0], [StockLevel(r["sku"], r["location"], r["bin"], int(r["on_hand"]), int(r["allocated"]),
                                int(r["available"]), int(r["on_order"]), int(r["in_transit"])) for r in rows]


def latest_snapshot(db: Executor, day: date, *, before: bool = False) -> dict | None:
    rows = db.execute(f"""
        SELECT * FROM inventory.stock_snapshot WHERE business_date {'<' if before else '='} :d
        ORDER BY business_date DESC, id DESC LIMIT 1""", {"d": day})
    return rows[0] if rows else None


# ---------------------------------------------------------------- the book

def book_as_of(db: Executor, day: date) -> dict[str, Book]:
    return {r["sku"]: Book(r["sku"], int(r["on_hand"]), int(r["value_minor"]))
            for r in db.execute("SELECT * FROM inventory.book_as_of(CAST(:d AS date))", {"d": day})}


def known_skus(db: Executor) -> set[str]:
    return {r["sku"] for r in db.execute("SELECT sku FROM master.sku")}


def quarantine_in_book(db: Executor) -> dict[str, int]:
    """Damaged units day 14 kept out of the average, waiting for the claim."""
    return {r["sku"]: int(r["n"]) for r in db.execute("""
        SELECT sku, sum(units_damaged)::integer AS n FROM inventory.wac_layer WHERE is_current GROUP BY sku""")}


# ---------------------------------------------------------------- the two looks

def _open_exception(db: Executor, sku: str) -> dict | None:
    rows = db.execute("""
        SELECT id, exception_key, status FROM ops.exception
        WHERE type = :t AND left(exception_key, length(:p)) = :p AND status NOT IN ('resolved', 'dismissed')
        ORDER BY id LIMIT 1""", {"t": EXCEPTION_TYPE, "p": f"stock:{sku}:"})
    return rows[0] if rows else None


def _title(line: Line) -> str:
    if not line.known:
        return f"{line.sku}: {line.counted} in the warehouse, a SKU the books don't know"
    d = line.difference
    way = f"{-d} short" if d < 0 else f"{d} over"
    return (f"{line.sku}: {line.counted} counted by the warehouse, {line.book} in the books "
            f"({way}, {_usd(line.value_minor)} USD at average cost)")


def _raise(db: Executor, line: Line, day: date, snapshot_id: int, by: str) -> int:
    """Link to the SKU's open stock exception if there is one, otherwise raise a new one."""
    got = _open_exception(db, line.sku)
    if got:
        return int(got["id"])
    evidence = {"sku": line.sku, "businessDate": day.isoformat(), "snapshotId": snapshot_id,
                "counted": line.counted, "quarantine": line.quarantine, "book": line.book,
                "difference": line.difference, "byLocation": line.by_location,
                "reason": "unknown_sku" if not line.known else "count_differs",
                "value": _usd(line.value_minor), "seenOnTwoLooks": True}
    eid, _ = exceptions_repo.raise_exception(
        db, key=f"stock:{line.sku}:{day.isoformat()}", type=EXCEPTION_TYPE, title=_title(line),
        detail=("Still different after the book had a day to catch up. Recount the bins, then record the count: "
                "the difference is posted at the average cost."), source_code="stock_recon",
        amount_minor=line.value_minor or None, currency=USD if line.value_minor else None,
        evidence=evidence, raised_by=by)
    return int(eid)


def _run(db: Executor, snapshot_id: int, kind: str, by: str) -> dict:
    head, levels = _snapshot(db, snapshot_id)
    day = _d(head["business_date"])
    lines = reconcile.compare(levels, book_as_of(db, day), known_skus(db))
    earlier: dict[str, str] = {}
    if kind == reconcile.CONFIRM:
        first = db.execute("""SELECT id FROM inventory.stock_recon WHERE snapshot_id = :s AND kind = 'first_look'
                              ORDER BY id DESC LIMIT 1""", {"s": snapshot_id})
        if first:
            earlier = {r["sku"]: r["status"] for r in db.execute(
                "SELECT sku, status FROM inventory.stock_recon_line WHERE recon_id = :r", {"r": first[0]["id"]})}
    statuses = {ln.sku: (reconcile.first_look(ln) if kind == reconcile.FIRST_LOOK
                         else reconcile.confirm(ln, earlier.get(ln.sku))) for ln in lines}
    exception_ids = {ln.sku: _raise(db, ln, day, snapshot_id, by) for ln in lines if reconcile.raises(statuses[ln.sku])}
    q_book = quarantine_in_book(db)
    totals: dict[str, int] = {}
    for ln in lines:
        for loc, n in ln.by_location.items():
            totals[loc] = totals.get(loc, 0) + n
    count = {s: sum(1 for v in statuses.values() if v == s) for s in reconcile.STATUSES}
    summary = {"lines": len(lines), **{k: v for k, v in count.items() if v},
               "byLocation": dict(sorted(totals.items())),
               "differenceValue": _usd(sum(ln.value_minor for ln in lines if statuses[ln.sku] != reconcile.MATCHED)),
               "quarantine": {ln.sku: {"warehouse": ln.quarantine, "book": q_book.get(ln.sku, 0)}
                              for ln in lines if ln.quarantine or q_book.get(ln.sku)},
               "exceptions": sorted(exception_ids.values())}
    with db.transaction() as tx:
        rid = int(tx.execute("""
            INSERT INTO inventory.stock_recon (snapshot_id, business_date, kind, book_as_of, summary, ran_by)
            VALUES (:s, :d, :k, :d, CAST(:sum AS jsonb), :by) RETURNING id""",
            {"s": snapshot_id, "d": day, "k": kind, "sum": json.dumps(summary), "by": by})[0]["id"])
        for ln in lines:
            tx.execute("""
                INSERT INTO inventory.stock_recon_line (recon_id, sku, counted, quarantine, book, difference, value_minor,
                                                        status, by_location, exception_id)
                VALUES (:r, :sku, :c, :q, :b, :diff, :v, :st, CAST(:loc AS jsonb), :e)""",
                {"r": rid, "sku": ln.sku, "c": ln.counted, "q": ln.quarantine, "b": ln.book, "diff": ln.difference,
                 "v": ln.value_minor, "st": statuses[ln.sku], "loc": json.dumps(ln.by_location),
                 "e": exception_ids.get(ln.sku)})
    return {"reconId": rid, "kind": kind, "businessDate": day.isoformat(), "snapshotId": snapshot_id, **summary,
            "statuses": statuses}


def first_look(db: Executor, snapshot_id: int, *, by: str = BY) -> dict:
    return _run(db, snapshot_id, reconcile.FIRST_LOOK, by)


def confirm(db: Executor, snapshot_id: int, *, by: str = BY) -> dict:
    return _run(db, snapshot_id, reconcile.CONFIRM, by)


def nightly(db: Executor, day: date, *, by: str = BY) -> dict:
    """Tonight's first look, and the second look at the latest earlier count."""
    out: dict = {"businessDate": day.isoformat()}
    today = latest_snapshot(db, day)
    if today is None:
        raise NotFound(f"no stock snapshot for {day}")
    out["firstLook"] = first_look(db, int(today["id"]), by=by)
    before = latest_snapshot(db, day, before=True)
    out["confirm"] = confirm(db, int(before["id"]), by=by) if before else None
    return out


# ---------------------------------------------------------------- recounts

def record_count(db: Executor, sku: str, counted: int, counted_on: date, *, actor: lifecycle.Actor,
                 note: str) -> dict:
    """A person recounted the SKU's sellable units (damage bins left out).

    A difference to the book as of that day is posted as an adjustment: units short leave at the
    average, units found come in at the average. The SKU's open stock exception is then closed:
    stock_adjusted with the adjustment's ref, or no_action_needed when the count agrees."""
    sku = sku.strip().upper()
    if counted < 0:
        raise Refused("a count is zero or more")
    if not note.strip():
        raise Refused("say what was counted and where")
    book = book_as_of(db, counted_on).get(sku)
    if book is None:
        raise Refused(f"{sku} has no stock in the books; set it up before counting it")
    diff = counted - book.on_hand
    exc = _open_exception(db, sku)
    ev = None
    if exc:
        if diff:
            ev = lifecycle.Event("resolve", note=note, resolution="stock_adjusted",
                                 details={"adjustment_ref": f"count:{sku}:{counted_on.isoformat()}", "counted": counted,
                                          "book": book.on_hand})
        else:
            ev = lifecycle.Event("dismiss", note=note, resolution="no_action_needed",
                                 details={"note": note, "counted": counted, "book": book.on_hand})
        lifecycle.check(exceptions_repo.get(db, int(exc["id"])), ev, actor)   # refuse before anything moves
    ref, movement, value = None, None, 0
    if diff:
        ref = f"count:{sku}:{counted_on.isoformat()}"
        found = None
        if diff > 0:
            pos = wac_repo.position(db, sku)
            if pos.on_hand <= 0:
                raise Refused(f"{sku}: found units with nothing on hand to take a cost from; a person sets the cost")
            found = Money(share_half_even(pos.value_minor, diff, pos.on_hand), USD)
        try:
            movement = wac_repo.adjust(db, sku, diff, ref, counted_on, found, by=actor.id)
        except wac_repo.Refused as e:
            raise Refused(str(e)) from e
        value = int(movement["value_minor"])
    db.execute("""
        INSERT INTO inventory.stock_count (sku, counted_on, counted, book, value_minor, adjustment_ref, movement_id,
                                           exception_id, counted_by, note)
        VALUES (:sku, :on, :c, :b, :v, :ref, :m, :e, :by, :note)
        ON CONFLICT (sku, counted_on) DO NOTHING""",
        {"sku": sku, "on": counted_on, "c": counted, "b": book.on_hand, "v": value, "ref": ref,
         "m": int(movement["id"]) if movement else None, "e": int(exc["id"]) if exc else None, "by": actor.id,
         "note": note})
    closed = exceptions_repo.act(db, int(exc["id"]), ev, actor) if exc else None
    return {"sku": sku, "countedOn": counted_on.isoformat(), "counted": counted, "book": book.on_hand,
            "difference": diff, "value": _usd(value), "adjustmentRef": ref,
            "wacAfter": str(movement["wac_after"]) if movement else None,
            "exception": {"key": exc["exception_key"], "status": closed["status"],
                          "resolution": closed["resolution"]} if exc else None}


def shrink(db: Executor, start: date, end: date) -> dict:
    """Units and value recounts wrote off (and found) between two dates, against the stock carried
    at the end. Shrink is what went missing; units found are shown, never netted against it."""
    rows = db.execute("""
        SELECT sku, sum(difference)::integer AS units, sum(value_minor)::bigint AS value,
               sum(CASE WHEN difference < 0 THEN -value_minor ELSE 0 END)::bigint AS lost,
               sum(CASE WHEN difference > 0 THEN value_minor ELSE 0 END)::bigint AS found
        FROM inventory.stock_count WHERE counted_on BETWEEN :a AND :b GROUP BY sku ORDER BY sku""",
        {"a": start, "b": end})
    books = book_as_of(db, end)
    carried = sum(b.value_minor for b in books.values())
    lost = sum(int(r["lost"]) for r in rows)
    per = []
    for r in rows:
        b = books.get(r["sku"])
        per.append({"sku": r["sku"], "units": int(r["units"]), "lost": _usd(int(r["lost"])),
                    "found": _usd(int(r["found"])),
                    "rate": str(reconcile.shrink_rate(int(r["lost"]), (b.value_minor if b else 0) + int(r["lost"])))})
    return {"from": start.isoformat(), "to": end.isoformat(), "lost": _usd(lost),
            "found": _usd(sum(int(r["found"]) for r in rows)), "carried": _usd(carried),
            "rate": str(reconcile.shrink_rate(lost, carried + lost)), "bySku": per}


# ---------------------------------------------------------------- planning inputs

def load_backfill(db: Executor, doc: dict, *, by: str) -> dict:
    """Policies, pre-TrueMargin lead times and weekly sales (tests/fixtures/example/stock_reorder.json
    has the shape). Policies are upserted; history and weeks already loaded are left as they are."""
    with db.transaction() as tx:
        for p in doc.get("policies", []):
            tx.execute("""
                INSERT INTO inventory.reorder_policy (sku, supplier_code, quoted_lead_days, quote_basis, moq,
                                                      units_per_carton, service_level, review_days, updated_by)
                VALUES (:sku, :sup, :q, :basis, :moq, :upc, CAST(:sl AS numeric), :rev, :by)
                ON CONFLICT (sku) DO UPDATE SET supplier_code = EXCLUDED.supplier_code,
                    quoted_lead_days = EXCLUDED.quoted_lead_days, quote_basis = EXCLUDED.quote_basis,
                    moq = EXCLUDED.moq, units_per_carton = EXCLUDED.units_per_carton,
                    service_level = EXCLUDED.service_level, review_days = EXCLUDED.review_days,
                    updated_by = EXCLUDED.updated_by, updated_at = now()""",
                {"sku": p["sku"], "sup": p["supplier_code"], "q": int(p["quoted_lead_days"]), "basis": p["quote_basis"],
                 "moq": int(p["moq"]), "upc": int(p["units_per_carton"]), "sl": str(p["service_level"]),
                 "rev": int(p["review_days"]), "by": by})
        for h in doc.get("lead_time_history", []):
            tx.execute("""
                INSERT INTO inventory.lead_time_history (po_number, supplier_code, mode, ordered_on, loaded_on,
                                                         discharged_on, out_on, received_on, note, loaded_by)
                VALUES (:po, :sup, :mode, :o, :l, :d, :out, :r, :note, :by) ON CONFLICT (po_number) DO NOTHING""",
                {"po": h["po_number"], "sup": h["supplier_code"], "mode": h.get("mode", "FCL"), "o": _d(h["ordered_on"]),
                 "l": _d(h.get("loaded_on")), "d": _d(h.get("discharged_on")), "out": _d(h.get("out_on")),
                 "r": _d(h["received_on"]), "note": h.get("note", ""), "by": by})
        for w in doc.get("demand", []):
            tx.execute("""
                INSERT INTO inventory.demand_week (sku, week_start, units, in_stock, source)
                VALUES (:sku, :w, :u, :s, :src) ON CONFLICT (sku, week_start) DO NOTHING""",
                {"sku": w["sku"], "w": _d(w["week_start"]), "u": int(w["units"]), "s": bool(w.get("in_stock", True)),
                 "src": w.get("source", "backfill")})
    return {"policies": len(doc.get("policies", [])), "history": len(doc.get("lead_time_history", [])),
            "weeks": len(doc.get("demand", []))}


def policy(db: Executor, sku: str) -> dict:
    rows = db.execute("SELECT * FROM inventory.reorder_policy WHERE sku = :s", {"s": sku})
    if not rows:
        raise NotFound(f"no reorder policy for {sku}")
    return rows[0]


def _local_day(ts, offset_min) -> date:
    """The port's local day of a milestone stored in UTC (day 6 keeps the port's offset beside it)."""
    t = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts).replace(" ", "T"))
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc).replace(tzinfo=None)
    return (t + timedelta(minutes=int(offset_min or 0))).date()


def observations(db: Executor, supplier_code: str, as_of: date, mode: str = "FCL") -> list[lead_time.Observation]:
    """Every sea order of the supplier received by `as_of`: TrueMargin's own POs (PO date to the last
    current receipt, legs from the container milestones), then the backfilled ones."""
    out: list[lead_time.Observation] = []
    mine = db.execute("""
        SELECT p.po_number, p.order_date, max(r.received_on) AS received_on
        FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
        JOIN inventory.receipt r ON r.po_number = p.po_number AND r.is_current
        WHERE s.code = :s AND p.containerized AND p.status IN ('received', 'closed')
        GROUP BY p.po_number, p.order_date HAVING max(r.received_on) <= :a ORDER BY p.order_date""",
        {"s": supplier_code, "a": as_of})
    for po in mine:
        events = db.execute("""
            SELECT e.code, min(e.occurred_at) AS at, min(e.utc_offset_min) AS off
            FROM logistics.shipment_po sp JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
            JOIN logistics.container c ON c.shipment_id = sp.shipment_id
            JOIN logistics.milestone_event e ON e.container_id = c.id AND NOT e.invalidated
            WHERE p.po_number = :p AND e.code IN ('vessel_loaded', 'vessel_discharged', 'full_out')
            GROUP BY e.code""", {"p": po["po_number"]})
        at = {e["code"]: _local_day(e["at"], e["off"]) for e in events}
        out.append(lead_time.Observation(
            po["po_number"], supplier_code, _d(po["order_date"]), _d(po["received_on"]),
            at.get("vessel_loaded"), at.get("vessel_discharged"), at.get("full_out"), mode, "truemargin"))
    seen = {o.po_number for o in out}
    for h in db.execute("""SELECT * FROM inventory.lead_time_history WHERE supplier_code = :s AND mode = :m
                           AND received_on <= :a ORDER BY ordered_on""", {"s": supplier_code, "m": mode, "a": as_of}):
        if h["po_number"] in seen:
            continue
        out.append(lead_time.Observation(
            h["po_number"], supplier_code, _d(h["ordered_on"]), _d(h["received_on"]), _d(h["loaded_on"]),
            _d(h["discharged_on"]), _d(h["out_on"]), h["mode"], "backfill", h["note"]))
    return sorted(out, key=lambda o: o.ordered_on)


def weeks(db: Executor, sku: str, as_of: date, n: int = HISTORY_WEEKS) -> tuple[list[reorder.Week], str]:
    """The n whole weeks (Monday to Sunday) before the week of `as_of`. A week with Shopify sales in
    day 19's tables is taken from them; the others from the backfill. Weeks in neither are left out."""
    this_monday = as_of - timedelta(days=as_of.weekday())
    first = this_monday - timedelta(weeks=n)
    sold = {_d(r["w"]): int(r["units"]) for r in db.execute("""
        SELECT date_trunc('week', o.created_at AT TIME ZONE 'America/New_York')::date AS w,
               sum(l.quantity)::integer AS units
        FROM sales.shop_order o JOIN sales.shop_order_line l ON l.order_id = o.order_id
        WHERE NOT o.test AND l.sku = :sku
          AND (o.created_at AT TIME ZONE 'America/New_York')::date >= :a
          AND (o.created_at AT TIME ZONE 'America/New_York')::date < :b
        GROUP BY 1""", {"sku": sku, "a": first, "b": this_monday})}
    back = {_d(r["week_start"]): r for r in db.execute("""
        SELECT * FROM inventory.demand_week WHERE sku = :sku AND week_start >= :a AND week_start < :b""",
        {"sku": sku, "a": first, "b": this_monday})}
    out, sources = [], set()
    for i in range(n):
        w = first + timedelta(weeks=i)
        if w in sold:
            out.append(reorder.Week(w, sold[w], True))
            sources.add("shopify")
        elif w in back:
            out.append(reorder.Week(w, int(back[w]["units"]), bool(back[w]["in_stock"])))
            sources.add(back[w]["source"])
    return out, "+".join(sorted(sources)) or "none"


def on_order(db: Executor, sku: str, as_of: date) -> list[dict]:
    """Units of the SKU on open POs placed by `as_of`, less what was already accepted on them."""
    rows = db.execute("""
        SELECT p.po_number, p.order_date, p.expected_ship_date, s.code AS supplier_code, i.code AS item_code,
               l.quantity * i.units_per_uom AS units
        FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
        JOIN purchasing.po_line l ON l.po_id = p.id JOIN master.supplier_item i ON i.id = l.supplier_item_id
        WHERE p.status IN ('issued', 'confirmed', 'shipped') AND p.order_date <= :a ORDER BY p.po_number""",
        {"a": as_of})
    out = []
    for r in rows:
        if wac_repo._sku_for(db, r["supplier_code"], r["item_code"]) != sku:
            continue
        got = db.execute("SELECT accepted FROM inventory.received_by_sku WHERE po_number = :p AND sku = :s",
                         {"p": r["po_number"], "s": sku})
        units = max(int(r["units"]) - (int(got[0]["accepted"]) if got else 0), 0)
        if units:
            out.append({"poNumber": r["po_number"], "orderedOn": str(r["order_date"]), "units": units})
    return out


def reorder_view(db: Executor, sku: str, as_of: date) -> dict:
    sku = sku.strip().upper()
    p = policy(db, sku)
    obs = observations(db, p["supplier_code"], as_of)
    if not obs:
        raise NotFound(f"no lead time history for {p['supplier_code']}")
    lt = lead_time.summary(obs, int(p["quoted_lead_days"]))
    lt_stats = lead_time.stats([o.total_days for o in obs])
    wk, source = weeks(db, sku, as_of)
    d = reorder.demand(wk)
    z = reorder.z_for(str(p["service_level"]))
    measured = reorder.from_stats(d, lt_stats, z)
    quoted = reorder.from_quote(d, int(p["quoted_lead_days"]), z)
    book = book_as_of(db, as_of).get(sku, Book(sku, 0, 0))
    incoming = on_order(db, sku, as_of)
    position = book.on_hand + sum(o["units"] for o in incoming)
    s = reorder.suggest(measured, position, d, int(p["review_days"]), int(p["moq"]), int(p["units_per_carton"]))
    by_quote = reorder.suggest(quoted, position, d, int(p["review_days"]), int(p["moq"]), int(p["units_per_carton"]))
    cover = (Decimal(position) / d.per_day).quantize(Decimal("0.1")) if d.per_day else None
    return {
        "sku": sku, "asOf": as_of.isoformat(), "supplierCode": p["supplier_code"],
        "serviceLevel": str(p["service_level"]), "leadTime": {**lt, "quoteBasis": p["quote_basis"]},
        "demand": {**d.as_json(), "source": source},
        "reorderPoint": measured.as_json(), "ifQuoted": quoted.as_json(),
        "position": {"onHand": book.on_hand, "onOrder": incoming, "total": position,
                     "daysOfCover": str(cover) if cover is not None else None},
        "suggestion": {**s.as_json(), "moq": int(p["moq"]), "unitsPerCarton": int(p["units_per_carton"]),
                       "reviewDays": int(p["review_days"])},
        "byQuote": by_quote.as_json(),
        "notes": _notes(d, lt),
    }


def _notes(d: reorder.Demand, lt: dict) -> list[str]:
    out = []
    if d.lumpy:
        out.append(f"lumpy demand: {len(d.spikes)} week(s) over {reorder.SPIKE}x the median ({', '.join(d.spikes)}); "
                   "plan a promotion on its own instead of carrying it in safety stock")
    if d.weeks_left_out:
        out.append(f"{len(d.weeks_left_out)} out-of-stock week(s) left out of demand: zero sales there measured the "
                   "shelf, not the customers")
    bad = [o["poNumber"] for o in lt["observations"] if o["legsProblem"] and o["legsProblem"] != "no milestones"]
    if bad:
        out.append(f"legs not used for {', '.join(bad)}: milestone dates disagree with the order and receipt dates")
    out.append("the suggestion is per SKU: round the order to fill the container across SKUs before sending it")
    return out


# ---------------------------------------------------------------- the read API

def _lines(db: Executor, recon_id: int) -> list[dict]:
    rows = db.execute("""
        SELECT l.*, e.exception_key FROM inventory.stock_recon_line l LEFT JOIN ops.exception e ON e.id = l.exception_id
        WHERE l.recon_id = :r ORDER BY l.sku""", {"r": recon_id})
    return [{"sku": r["sku"], "counted": int(r["counted"]), "quarantine": int(r["quarantine"]),
             "book": None if r["book"] is None else int(r["book"]), "difference": int(r["difference"]),
             "value": _usd(int(r["value_minor"])), "status": r["status"], "byLocation": _j(r["by_location"]),
             "exception": r["exception_key"]} for r in rows]


def annual_values(db: Executor, as_of: date) -> dict[str, int]:
    """Units a year at the current average: the 13 weeks before as_of, times four."""
    books = book_as_of(db, as_of)
    out = {}
    for sku in sorted({r["sku"] for r in db.execute("SELECT sku FROM inventory.reorder_policy")} | set(books)):
        b = books.get(sku)
        if not b or b.on_hand <= 0:
            continue
        wk, _ = weeks(db, sku, as_of)
        sold = sum(w.units for w in wk if w.in_stock)
        used = sum(1 for w in wk if w.in_stock)
        if not used:
            continue
        per_year = Decimal(sold) * 52 / used
        out[sku] = int((per_year * b.value_minor / b.on_hand).to_integral_value())
    return out


def reconciliation(db: Executor, day: date) -> dict:
    runs = {r["kind"]: r for r in db.execute(
        "SELECT * FROM inventory.stock_recon_current WHERE business_date = :d", {"d": day})}
    if not runs:
        raise NotFound(f"no reconciliation for {day}")
    out: dict = {"businessDate": day.isoformat()}
    for kind in (reconcile.FIRST_LOOK, reconcile.CONFIRM):
        r = runs.get(kind)
        out["firstLook" if kind == reconcile.FIRST_LOOK else "confirm"] = None if r is None else {
            "reconId": int(r["id"]), "snapshotId": int(r["snapshot_id"]), "ranAt": str(r["ran_at"]),
            "summary": _j(r["summary"]), "lines": _lines(db, int(r["id"]))}
    open_skus = {r["exception_key"].split(":")[1] for r in db.execute("""
        SELECT exception_key FROM ops.exception WHERE type = :t AND status NOT IN ('resolved', 'dismissed')""",
        {"t": EXCEPTION_TYPE})}
    classes = reconcile.abc(annual_values(db, day))
    monday = day + timedelta(days=7 - day.weekday())
    out["cycleCounts"] = {
        "classes": [{"sku": c.sku, "abc": c.abc, "share": str(c.share), "countsPerYear": c.counts_per_year,
                     "annualValue": _usd(c.annual_value_minor)} for c in classes],
        "plan": reconcile.schedule(classes, monday, 13, open_skus)}
    month = day.replace(day=1)
    out["shrinkMonthToDate"] = shrink(db, month, day)
    return out
