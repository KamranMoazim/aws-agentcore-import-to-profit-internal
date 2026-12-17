"""Inventory at weighted average cost, the valuation of record (day 14).

The arithmetic lives in Postgres (db/migrations/V022__wac.sql): `inventory.apply_movement` and
`inventory.apply_true_up` lock the SKU's `inventory.sku_cost` row with SELECT ... FOR UPDATE,
compute the new average and write the movement in the caller's transaction. This module
gathers the inputs and calls them:

    value_po      a receipt was stored: value each accepted unit at its landed cost (a layer)
    issue         a sale or a write-off takes units out at the average
    true_up       a freight bill or the 7501 changed what a received shipment cost
    cost_view     a SKU's average, layers and movements, for GET /inventory/{sku}/cost

Several SKUs in one transaction are always locked in SKU order, so two valuations never wait
on each other in a circle.

Stand-ins, until other days land: the landed cost is truemargin/inventory/landed_stub.py (day
10 replaces it); supplier items map to SKUs through truemargin/receiving/sku_map.py when day 4's
confirmed mapping has none.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from fractions import Fraction

from db import duty_repo, fx_repo
from db.executor import DatabaseError, Executor
from db.purchasing_repo import NotFound
from truemargin import margin
from truemargin.inventory import landed_stub, wac
from truemargin.inventory.landed_stub import Landed, NotReady
from truemargin.money import Money
from truemargin.receiving import sku_map

BY = "truemargin-wac"
USD = "USD"
NOT_READY_MATCH = ("awaiting_receipt", "awaiting_invoice", "partial")
COSTS = {"freight": "volume", "duty": "value"}


class Refused(ValueError):
    """The stock cannot take this movement (more out than on hand, a changed replay)."""


def _j(v):
    return json.loads(v) if isinstance(v, str) else v


def _d(v) -> date | None:
    return None if v is None else date.fromisoformat(str(v)[:10])


def _first_line(e: Exception) -> str:
    return str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__


def _move(tx: Executor, sku: str, kind: str, ref: str, units: int, value: int, on: date, by: str,
          shipment_ref: str | None = None, layer_key: str | None = None) -> dict:
    try:
        return tx.execute("""
            SELECT * FROM inventory.apply_movement(CAST(:sku AS text), CAST(:kind AS text), CAST(:ref AS text),
                CAST(:units AS integer), CAST(:value AS bigint), CAST(:on AS date), CAST(:by AS text),
                CAST(:shp AS text), CAST(:lk AS text))""",
            {"sku": sku, "kind": kind, "ref": ref, "units": units, "value": value, "on": on, "by": by,
             "shp": shipment_ref, "lk": layer_key})[0]
    except DatabaseError as e:
        raise Refused(_first_line(e)) from e


def position(db: Executor, sku: str) -> wac.Position:
    rows = db.execute("SELECT on_hand, value_minor FROM inventory.sku_cost WHERE sku = :s", {"s": sku})
    if not rows:
        return wac.Position(sku)
    return wac.Position(sku, int(rows[0]["on_hand"]), int(rows[0]["value_minor"]))


def raise_exception(db: Executor, *, key: str, type_: str, title: str, evidence: dict, owner: str = "ops",
                    po_number: str | None = None, shipment_ref: str | None = None,
                    amount: Money | None = None, by: str = BY) -> bool:
    rows = db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, po_number, shipment_ref,
                                   amount_minor, currency, evidence, raised_by)
        VALUES (:k, :t, 'inventory', 'open', :o, :title, :po, :shp, :amt, :cur, CAST(:ev AS jsonb), :by)
        ON CONFLICT (exception_key) DO NOTHING RETURNING id""",
        {"k": key, "t": type_, "o": owner, "title": title[:300], "po": po_number, "shp": shipment_ref,
         "amt": amount.minor if amount else None, "cur": amount.currency if amount else None,
         "ev": json.dumps(evidence, default=str), "by": by})
    return bool(rows)


# ---------------------------------------------------------------- what a shipment cost (stand-in)

def _sku_for(db: Executor, supplier_code: str, item_code: str) -> str | None:
    rows = db.execute("""
        SELECT k.sku FROM master.supplier_item i JOIN master.supplier s ON s.id = i.supplier_id
        JOIN master.sku_mapping m ON m.supplier_item_id = i.id AND m.retired_at IS NULL
        JOIN master.sku k ON k.id = m.sku_id
        WHERE s.code = :s AND i.code = :i""", {"s": supplier_code, "i": item_code})
    return rows[0]["sku"] if rows else sku_map.sku_for(supplier_code, item_code)


def shipment_ref_of(db: Executor, po_number: str) -> str | None:
    rows = db.execute("""
        SELECT DISTINCT s.shipment_ref FROM inventory.receipt r JOIN logistics.shipment s ON s.id = r.shipment_id
        WHERE r.is_current AND r.po_number = :p""", {"p": po_number})
    return rows[0]["shipment_ref"] if len(rows) == 1 else None


def receipts(db: Executor, shipment_ref: str) -> list[dict]:
    return db.execute("""
        SELECT r.id AS receipt_id, r.external_task_id, r.po_number, r.received_on, l.sku,
               l.received_quantity AS received, l.damaged_quantity AS damaged
        FROM inventory.receipt r JOIN logistics.shipment s ON s.id = r.shipment_id
        JOIN inventory.receipt_line l ON l.receipt_id = r.id
        WHERE r.is_current AND s.shipment_ref = :s AND l.received_quantity > 0
        ORDER BY l.sku, r.received_on, r.id""", {"s": shipment_ref})


def shipment_input(db: Executor, shipment_ref: str) -> tuple[landed_stub.Shipment, dict[str, str]]:
    """Everything the landed cost stand-in needs, from days 3, 8, 11, 12 and 18's tables, and
    the SKUs received but not ready to value yet (no match, no rate) with the reason."""
    head = db.execute("""SELECT id, mode, container_type, container_count FROM logistics.shipment
                         WHERE shipment_ref = :s""", {"s": shipment_ref})
    if not head:
        raise NotFound(shipment_ref)
    s = head[0]
    pos = db.execute("""
        SELECT p.po_number, sup.code AS supplier_code FROM logistics.shipment_po sp
        JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
        JOIN master.supplier sup ON sup.id = p.supplier_id
        WHERE sp.shipment_id = :s ORDER BY p.po_number""", {"s": s["id"]})
    volume: dict[str, Decimal] = {}
    invoice_date: dict[str, date | None] = {}
    for po in pos:
        rows = db.execute("""
            SELECT l.item_code, sum(l.volume_cm3) AS cm3 FROM docs.packing_list_line l
            WHERE l.document_id = (SELECT max(document_id) FROM docs.packing_list WHERE po_number = :p)
            GROUP BY l.item_code""", {"p": po["po_number"]})
        for r in rows:
            sku = _sku_for(db, po["supplier_code"], r["item_code"])
            if sku is None:
                raise NotReady(f"{shipment_ref}: {po['supplier_code']} {r['item_code']} is not mapped to a SKU")
            volume[sku] = volume.get(sku, Decimal(0)) + Decimal(int(r["cm3"])) / Decimal(1_000_000)
        inv = db.execute("""SELECT invoice_date FROM docs.commercial_invoice WHERE po_number = :p
                            ORDER BY document_id DESC LIMIT 1""", {"p": po["po_number"]})
        invoice_date[po["po_number"]] = _d(inv[0]["invoice_date"]) if inv else None
    got = {}
    for r in receipts(db, shipment_ref):
        g = got.setdefault(r["sku"], {"received": 0, "damaged": 0, "po": r["po_number"], "on": _d(r["received_on"])})
        g["received"] += int(r["received"])
        g["damaged"] += int(r["damaged"])
    pay = {}
    for r in db.execute("""
            SELECT m.po_number, m.sku, m.status, m.currency, m.payable_minor FROM matching.match_result m
            WHERE m.is_current AND m.line_no IS NOT NULL AND m.po_number = ANY(string_to_array(:pos, ','))""",
            {"pos": ",".join(p["po_number"] for p in pos)}):
        pay[r["sku"]] = r
    est = duty_repo.latest_estimate(db, shipment_ref)
    duty, entered, fee_total, entry_date = {}, {}, None, None
    if est:
        detail = _j(est["detail"])
        for ln in detail.get("lines", []):
            if ln.get("sku"):
                duty[ln["sku"]] = duty.get(ln["sku"], Money.zero(USD)) + Money.of(ln["duty"], USD)
                entered[ln["sku"]] = entered.get(ln["sku"], Money.zero(USD)) + Money.of(ln["enteredValue"], USD)
        fee_total = Money(int(est["mpf_minor"]) + int(est["hmf_minor"]), USD)
        entry_date = _d(est["entry_date"])
    rates, rate_dates, lines, waiting = {}, {}, [], {}
    for sku in sorted(set(volume) | set(got)):
        g = got.get(sku, {"received": 0, "damaged": 0, "po": None, "on": None})
        goods = None
        if g["received"]:
            p = pay.get(sku)
            when = invoice_date.get(g["po"])
            if p is None or p["status"] in NOT_READY_MATCH:
                waiting[sku] = f"the three-way match has no payable amount yet ({p['status'] if p else 'not matched'})"
            elif p["currency"].strip() != USD and (r := fx_repo.rate_on(db, p["currency"].strip(), when)
                                                     if when else None) is None:
                waiting[sku] = f"no ECB {p['currency'].strip()} rate on or before {when}"
            else:
                goods = Money(int(p["payable_minor"]), p["currency"].strip())
                if goods.currency != USD:
                    rates[goods.currency], rate_dates[goods.currency] = r.rate, r.rate_date
        lines.append(landed_stub.SkuLine(sku, g["received"], g["damaged"], goods, volume.get(sku, Decimal(0)),
                                         invoice_date.get(g["po"]) if g["po"] else None, duty.get(sku),
                                         entered.get(sku)))
    first = min((g["on"] for g in got.values() if g["on"]), default=None)
    return landed_stub.Shipment(shipment_ref, s["mode"] or "FCL", tuple(lines), entry_date or first or date.today(),
                                s["container_type"], int(s["container_count"] or 1), rates, rate_dates, None,
                                fee_total), waiting


# ---------------------------------------------------------------- receipts

def layer_key(shipment_ref: str, sku: str, receipt: str) -> str:
    return f"{shipment_ref}:{sku}:{receipt}"


def _current_layers(db: Executor, shipment_ref: str, sku: str | None = None) -> list[dict]:
    return db.execute("""
        SELECT * FROM inventory.wac_layer WHERE is_current AND shipment_ref = :s
          AND (CAST(:sku AS text) IS NULL OR sku = CAST(:sku AS text)) ORDER BY sku, id""",
        {"s": shipment_ref, "sku": sku})


def receive_layer(tx: Executor, *, shipment_ref: str, po_number: str | None, receipt_id: int | None,
                  external_task_id: str, received_on: date, landed: Landed, by: str = BY,
                  reason: str = "received at the estimated landed cost") -> dict:
    """One layer in: the receipt movement (the average moves here) and the layer it belongs to."""
    key = layer_key(shipment_ref, landed.sku, external_task_id)
    m = _move(tx, landed.sku, wac.RECEIPT, key, landed.accepted, landed.accepted_minor, received_on, by,
              shipment_ref, key)
    if tx.execute("SELECT 1 AS x FROM inventory.wac_layer WHERE layer_key = :k", {"k": key}):
        return {"layer": key, "outcome": "replayed", "movement": m}
    tx.execute("""
        INSERT INTO inventory.wac_layer (layer_key, version, shipment_ref, sku, po_number, receipt_id, external_task_id,
            received_on, units_received, units_damaged, goods_minor, freight_minor, duty_minor, fees_minor,
            accepted_minor, quarantine_minor, volume, entered_minor, basis, receipt_movement_id, reason)
        VALUES (:k, 1, :s, :sku, :po, :rid, :task, :on, :rec, :dmg, :g, :f, :d, :fee, :acc, :q, :vol, :ent,
                CAST(:basis AS jsonb), :mid, :reason)""",
        {"k": key, "s": shipment_ref, "sku": landed.sku, "po": po_number, "rid": receipt_id, "task": external_task_id,
         "on": received_on, "rec": landed.received, "dmg": landed.damaged, "g": landed.goods.minor,
         "f": landed.freight.minor, "d": landed.duty.minor, "fee": landed.fees.minor, "acc": landed.accepted_minor,
         "q": landed.quarantine_minor, "vol": landed.volume, "ent": landed.entered.minor,
         "basis": json.dumps(landed.basis), "mid": m["id"], "reason": reason})
    return {"layer": key, "outcome": "valued", "movement": m}


def value_po(db: Executor, po_number: str, *, by: str = BY) -> dict:
    """Value the PO's current receipts that are not valued yet, at the shipment's landed cost.

    Idempotent: a receipt already valued is a replay. A receipt that changed after it was valued,
    a second receipt of the same SKU in one shipment, or units all damaged go to a person (ops)
    instead of guessing. Raises NotReady when the match or the exchange rate isn't there yet:
    the event is retried."""
    ref = shipment_ref_of(db, po_number)
    if ref is None:
        return {"poNumber": po_number, "outcome": "no_shipment", "layers": []}
    mine = [r for r in receipts(db, ref) if r["po_number"] == po_number]
    if not mine:
        return {"poNumber": po_number, "shipmentRef": ref, "outcome": "nothing_received", "layers": []}
    shipment, waiting = shipment_input(db, ref)
    stuck = {r["sku"]: waiting[r["sku"]] for r in mine if r["sku"] in waiting}
    if stuck:
        raise NotReady(f"{ref} {po_number}: " + "; ".join(f"{k}: {v}" for k, v in sorted(stuck.items())))
    landed = landed_stub.estimate(shipment)
    out, raised = [], []
    with db.transaction() as tx:
        for r in sorted(mine, key=lambda x: (x["sku"], x["receipt_id"])):
            sku, key = r["sku"], layer_key(ref, r["sku"], r["external_task_id"])
            layers = _current_layers(tx, ref, sku)
            same = [ly for ly in layers if ly["layer_key"] == key]
            if same:
                ly = same[0]
                if (int(ly["units_received"]), int(ly["units_damaged"])) == (int(r["received"]), int(r["damaged"])):
                    out.append({"layer": key, "outcome": "replayed"})
                    continue
                k = f"inventory:{key}:receipt_changed"
                if raise_exception(tx, key=k, type_="inventory.receipt_changed",
                                   title=f"{ref}: the {sku} receipt changed after it was valued "
                                         f"({ly['units_received']} -> {r['received']} received)",
                                   evidence={"layer": key, "valued": {"received": ly["units_received"],
                                                                      "damaged": ly["units_damaged"]},
                                             "now": {"received": r["received"], "damaged": r["damaged"]}},
                                   po_number=po_number, shipment_ref=ref):
                    raised.append(k)
                out.append({"layer": key, "outcome": "changed_after_valuation"})
                continue
            if layers:
                k = f"inventory:{ref}:{sku}:second_receipt"
                if raise_exception(tx, key=k, type_="inventory.split_receipt",
                                   title=f"{ref}: a second receipt of {sku}; the landed cost per unit needs a person",
                                   evidence={"valued": [ly["layer_key"] for ly in layers], "new": key},
                                   po_number=po_number, shipment_ref=ref):
                    raised.append(k)
                out.append({"layer": key, "outcome": "second_receipt"})
                continue
            got = landed[sku]
            if got.accepted <= 0:
                k = f"inventory:{key}:all_damaged"
                if raise_exception(tx, key=k, type_="inventory.all_damaged",
                                   title=f"{ref}: every {sku} received is damaged; nothing to value",
                                   evidence=got.as_dict(), po_number=po_number, shipment_ref=ref,
                                   amount=Money(got.quarantine_minor, USD)):
                    raised.append(k)
                out.append({"layer": key, "outcome": "all_damaged"})
                continue
            done = receive_layer(tx, shipment_ref=ref, po_number=po_number, receipt_id=int(r["receipt_id"]),
                                 external_task_id=r["external_task_id"], received_on=_d(r["received_on"]),
                                 landed=got, by=by)
            out.append({"layer": key, "outcome": done["outcome"], "units": got.accepted,
                        "value": str(Money(got.accepted_minor, USD).as_decimal()),
                        "quarantine": str(Money(got.quarantine_minor, USD).as_decimal()),
                        "wacAfter": str(done["movement"]["wac_after"])})
    return {"poNumber": po_number, "shipmentRef": ref, "outcome": "ok", "layers": out, "exceptionsRaised": raised}


# ---------------------------------------------------------------- sales and adjustments

def issue(db: Executor, sku: str, units: int, ref: str, on: date, *, by: str = BY) -> dict:
    """Units leave at the average. More than is on hand is refused, and ops hears about it."""
    try:
        with db.transaction() as tx:
            return _move(tx, sku, wac.ISSUE, ref, units, 0, on, by)
    except Refused as e:
        if "on hand" in str(e):
            raise_exception(db, key=f"inventory:{sku}:{ref}:oversold", type_="inventory.oversold",
                            title=f"{sku}: {ref} asks for {units}, more than is on hand",
                            evidence={"sku": sku, "ref": ref, "units": units, "on_hand": position(db, sku).on_hand,
                                      "refused": str(e)})
        raise


def adjust(db: Executor, sku: str, units: int, ref: str, on: date, value: Money | None = None, *, by: str = BY) -> dict:
    with db.transaction() as tx:
        return _move(tx, sku, wac.ADJUSTMENT, ref, units, value.minor if value else 0, on, by)


# ---------------------------------------------------------------- true-ups

def true_up(db: Executor, shipment_ref: str, cost: str, actual: Money, ref: str, on: date, *, final: bool = True,
            by: str = BY) -> dict:
    """A bill for a received shipment landed. The difference to what the layers carry is spread
    over its SKUs (freight by volume, duty by entered value), then within each layer: the
    damaged units' part to quarantine, the rest by `inventory.apply_true_up` between the layer's
    units still on hand (into stock, moving the average) and those already sold (5010)."""
    if cost not in COSTS:
        raise ValueError(f"a true-up is for freight or duty, not {cost}")
    if actual.currency != USD:
        raise ValueError("bills are true-upped in USD")
    with db.transaction() as tx:
        if tx.execute("SELECT 1 AS x FROM inventory.cost_true_up WHERE ref = :r", {"r": ref}):
            return {"ref": ref, "outcome": "replayed", **_true_up_row(tx, ref)}
        layers = _current_layers(tx, shipment_ref)
        if not layers:
            raise NotReady(f"{shipment_ref}: no valued receipts to true up yet")
        part = (lambda ly: int(ly["freight_minor"])) if cost == "freight" else \
            (lambda ly: int(ly["duty_minor"]) + int(ly["fees_minor"]))
        estimated = sum(part(ly) for ly in layers)
        variance = Money(actual.minor - estimated, USD)
        if COSTS[cost] == "volume" and any(Decimal(str(ly["volume"])) for ly in layers):
            weights = {ly["layer_key"]: Decimal(str(ly["volume"])) for ly in layers}
        elif COSTS[cost] == "value" and any(int(ly["entered_minor"]) for ly in layers):
            weights = {ly["layer_key"]: Decimal(int(ly["entered_minor"])) for ly in layers}
        else:
            weights = {ly["layer_key"]: Decimal(int(ly["units_received"])) for ly in layers}
        shares = margin.allocate(variance, weights) if variance.minor else {}
        to_stock = to_sold = to_q = 0
        lines = []
        for ly in sorted(layers, key=lambda x: (x["sku"], x["layer_key"])):          # lock in SKU order
            share = shares.get(ly["layer_key"], Money.zero(USD)).minor
            split = margin.allocate(Money(share, USD), {"accepted": int(ly["units_received"]) - int(ly["units_damaged"]),
                                                        "quarantine": int(ly["units_damaged"])}) if share else {}
            acc = split.get("accepted", Money.zero(USD)).minor
            q = split.get("quarantine", Money.zero(USD)).minor
            m = None
            if acc:
                try:
                    m = tx.execute("""SELECT * FROM inventory.apply_true_up(CAST(:k AS text), CAST(:r AS text),
                                          CAST(:s AS bigint), CAST(:on AS date), CAST(:by AS text))""",
                                   {"k": ly["layer_key"], "r": f"{ref}:{ly['layer_key']}", "s": acc, "on": on,
                                    "by": by})[0]
                except DatabaseError as e:
                    raise Refused(_first_line(e)) from e
            stock, sold = (int(m["value_minor"]), int(m["sold_minor"])) if m else (0, 0)
            to_stock, to_sold, to_q = to_stock + stock, to_sold + sold, to_q + q
            _new_version(tx, ly, cost, share, acc + q, q, final, m, f"{ref}: {cost} {Money(share, USD).as_decimal():+}")
            lines.append({"layer": ly["layer_key"], "sku": ly["sku"], "share": _dec(share), "toStock": _dec(stock),
                          "toSold": _dec(sold), "toQuarantine": _dec(q),
                          "wacAfter": str(m["wac_after"]) if m else None})
        tx.execute("""
            INSERT INTO inventory.cost_true_up (ref, shipment_ref, cost, estimated_minor, actual_minor, to_stock_minor,
                                                to_sold_minor, to_quarantine_minor, final, trued_up_on, recorded_by)
            VALUES (:r, :s, :c, :e, :a, :st, :so, :q, :f, :on, :by)""",
            {"r": ref, "s": shipment_ref, "c": cost, "e": estimated, "a": actual.minor, "st": to_stock, "so": to_sold,
             "q": to_q, "f": final, "on": on, "by": by})
    return {"ref": ref, "outcome": "recorded", "shipmentRef": shipment_ref, "cost": cost,
            "estimated": _dec(estimated), "actual": _dec(actual.minor), "variance": _dec(variance.minor),
            "toStock": _dec(to_stock), "toSold": _dec(to_sold), "toQuarantine": _dec(to_q), "layers": lines}


def _dec(minor: int) -> str:
    return str(Money(minor, USD).as_decimal())


def _true_up_row(db: Executor, ref: str) -> dict:
    r = db.execute("SELECT * FROM inventory.cost_true_up WHERE ref = :r", {"r": ref})[0]
    return {"shipmentRef": r["shipment_ref"], "cost": r["cost"], "variance": _dec(int(r["variance_minor"])),
            "toStock": _dec(int(r["to_stock_minor"])), "toSold": _dec(int(r["to_sold_minor"])),
            "toQuarantine": _dec(int(r["to_quarantine_minor"]))}


def _new_version(tx: Executor, ly: dict, cost: str, share: int, accepted_plus_q: int, q: int, final: bool,
                 m: dict | None, reason: str) -> None:
    """The layer as it now stands: what it cost, how sure we are. The old version stays."""
    freight, duty = int(ly["freight_minor"]), int(ly["duty_minor"])
    if cost == "freight":
        freight += share
    else:
        duty += share
    row = tx.execute("""
        INSERT INTO inventory.wac_layer (layer_key, version, shipment_ref, sku, po_number, receipt_id, external_task_id,
            received_on, units_received, units_damaged, goods_minor, freight_minor, duty_minor, fees_minor,
            accepted_minor, quarantine_minor, volume, entered_minor, freight_final, duty_final, basis,
            receipt_movement_id, change_movement_id, reason, is_current)
        SELECT layer_key, version + 1, shipment_ref, sku, po_number, receipt_id, external_task_id, received_on,
               units_received, units_damaged, goods_minor, :f, :d, fees_minor, accepted_minor + :acc,
               quarantine_minor + :q, volume, entered_minor,
               CASE WHEN :cost = 'freight' THEN CAST(:final AS boolean) ELSE freight_final END,
               CASE WHEN :cost = 'duty' THEN CAST(:final AS boolean) ELSE duty_final END,
               basis || jsonb_build_object(CAST(:cost AS text), CAST(:why AS text)), receipt_movement_id, :mid, :reason,
               false
        FROM inventory.wac_layer WHERE id = :id RETURNING id""",
        {"f": freight, "d": duty, "acc": accepted_plus_q - q, "q": q, "cost": cost, "final": final,
         "why": f"{'final' if final else 'updated'} by {reason}", "mid": m["id"] if m else None, "reason": reason,
         "id": ly["id"]})
    tx.execute("UPDATE inventory.wac_layer SET is_current = false, superseded_by = :n WHERE id = :id",
               {"n": row[0]["id"], "id": ly["id"]})
    tx.execute("UPDATE inventory.wac_layer SET is_current = true WHERE id = :n", {"n": row[0]["id"]})


# ---------------------------------------------------------------- reading

def still_on_hand(db: Executor, key: str) -> Fraction:
    """The layer's units still on the shelf under WAC (exact), as apply_true_up computes them."""
    ly = db.execute("SELECT sku, units_accepted, receipt_movement_id FROM inventory.wac_layer "
                    "WHERE layer_key = :k AND is_current", {"k": key})[0]
    outs = db.execute("""SELECT on_hand_before, on_hand_after FROM inventory.cost_movement
                         WHERE sku = :s AND id > :m AND units < 0 ORDER BY id""",
                      {"s": ly["sku"], "m": ly["receipt_movement_id"]})
    return wac.remaining(int(ly["units_accepted"]), [(int(o["on_hand_before"]), int(o["on_hand_after"])) for o in outs])


def cost_view(db: Executor, sku: str, *, limit: int = 100) -> dict:
    head = db.execute("SELECT * FROM inventory.stock_value WHERE sku = :s", {"s": sku})
    if not head:
        raise NotFound(sku)
    h = head[0]
    layers = db.execute("""
        SELECT layer_key, version, is_current, shipment_ref, po_number, external_task_id, received_on, units_received,
               units_damaged, units_accepted, goods_minor, freight_minor, duty_minor, fees_minor, landed_minor,
               accepted_minor, quarantine_minor, status, basis, reason, created_at
        FROM inventory.wac_layer WHERE sku = :s ORDER BY received_on, layer_key, version""", {"s": sku})
    moves = db.execute("""
        SELECT id, version, kind, ref, units, value_minor, sold_minor, on_hand_after, value_after, wac_before,
               wac_after, shipment_ref, moved_on, recorded_by
        FROM inventory.cost_movement WHERE sku = :s ORDER BY version DESC LIMIT :n""", {"s": sku, "n": limit})
    money = ("goods_minor", "freight_minor", "duty_minor", "fees_minor", "landed_minor", "accepted_minor",
             "quarantine_minor")
    return {
        "sku": sku, "onHand": int(h["on_hand"]), "value": _dec(int(h["value_minor"])), "unitCost": str(h["unit_cost"]),
        "currency": USD, "version": int(h["version"]),
        "layers": [{**{k: v for k, v in ly.items() if k not in money and k != "basis"},
                    **{k.removesuffix("_minor"): _dec(int(ly[k])) for k in money}, "basis": _j(ly["basis"]),
                    "unitCost": str((Decimal(int(ly["accepted_minor"])) / int(ly["units_accepted"]) / 100)
                                    .quantize(Decimal("0.0001")))}
                   for ly in layers],
        "movements": [{**{k: v for k, v in m.items() if k not in ("value_minor", "sold_minor", "value_after")},
                       "value": _dec(int(m["value_minor"])), "sold": _dec(int(m["sold_minor"])),
                       "valueAfter": _dec(int(m["value_after"]))} for m in moves],
    }
