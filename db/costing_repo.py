"""Landed cost runs in `costing` (day 10).

What goes in:

* **Lines**: each PO line in the shipment, with its SKU and HTS number (days 4 and 8), what the
  packing list says it took up (day 3: volume and gross weight, summed per item code), and its
  goods in dollars. A yuan PO is converted at the ECB rate for the date day 17 books its balance
  at (the factory's invoice date, else the day the goods went on board), then split over the
  lines by value so the lines add up to the converted total.
* **Costs**: day 9's current cost lines (accrued or actual freight, the accrued duty), except
  that once the broker's 7501 is in and adds up, duty, MPF and HMF are the 7501's.

What comes out is a new version in `costing.landed_cost_run`, with every cost's share of every
line and the cost per unit of each SKU, unless it would be identical to the latest version.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from db import freight_repo, fx_repo
from db.executor import Executor
from db.purchasing_repo import NotFound
from db.tracking_repo import shipment
from truemargin.costing.allocate import Cost, Line
from truemargin.costing.engine import ESTIMATE, FINAL, Result, inputs_hash, landed_cost
from truemargin.money import Money

USD = "USD"
FREE_TIME_SOURCE = "free_time:"


class NoRate(ValueError):
    """A foreign PO has no exchange rate for its date, so its goods have no dollar value yet."""


@dataclass(frozen=True)
class Inputs:
    lines: list[Line]
    line_nos: dict[str, tuple[str, int]]      # key -> (po_number, line_no)
    costs: list[Cost]
    duty_final: bool
    fx: dict
    notes: list[str]


def _j(v):
    return json.loads(v) if isinstance(v, str) else v


def _d(v) -> date | None:
    return date.fromisoformat(str(v)[:10]) if v else None


def _usd(minor: int) -> str:
    return str(Money(int(minor), USD).as_decimal())


# ---- what goes in -------------------------------------------------------------------------------

def _lines(db: Executor, s: dict) -> tuple[list[Line], dict, dict, list[str]]:
    rows = db.execute("""
        SELECT po.id AS po_id, po.po_number, po.currency, l.line_no, l.quantity, l.line_total_minor,
               i.code AS item_code, k.sku, k.hts_code,
               (SELECT c.invoice_date FROM docs.commercial_invoice c WHERE c.purchase_order_id = po.id
                ORDER BY c.document_id DESC LIMIT 1) AS invoice_date,
               (SELECT sum(pl.volume_cm3) FROM docs.packing_list p JOIN docs.packing_list_line pl USING (document_id)
                WHERE p.purchase_order_id = po.id AND pl.item_code = i.code) AS volume_cm3,
               (SELECT sum(pl.gross_g) FROM docs.packing_list p JOIN docs.packing_list_line pl USING (document_id)
                WHERE p.purchase_order_id = po.id AND pl.item_code = i.code) AS gross_g
        FROM logistics.shipment_po sp
        JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
        JOIN purchasing.po_line l ON l.po_id = po.id
        JOIN master.supplier_item i ON i.id = l.supplier_item_id
        LEFT JOIN master.sku_mapping m ON m.supplier_item_id = i.id AND m.retired_at IS NULL
        LEFT JOIN master.sku k ON k.id = m.sku_id
        WHERE sp.shipment_id = :s ORDER BY po.po_number, l.line_no""", {"s": s["id"]})
    if not rows:
        raise NotFound(f"{s['shipment_ref']} has no PO lines")
    unmapped = [f"{r['po_number']} line {r['line_no']}" for r in rows if r["sku"] is None]
    if unmapped:
        raise freight_repo.Invalid(f"{', '.join(unmapped)} not mapped to a SKU yet: a landed cost needs one per line")

    on_board = freight_repo._loaded_on(db, s["shipment_ref"]) or _d(s.get("etd"))
    by_po: dict[str, list[dict]] = {}
    for r in rows:
        by_po.setdefault(r["po_number"], []).append(r)
    lines, line_nos, fx, notes = [], {}, {}, []
    for po, prs in by_po.items():
        cur = prs[0]["currency"]
        foreign = [int(r["line_total_minor"]) for r in prs]
        if cur == USD:
            goods = [Money(m, USD) for m in foreign]
        else:
            on = _d(prs[0]["invoice_date"]) or on_board
            rate = fx_repo.rate_on(db, cur, on) if on else None
            if rate is None:
                raise NoRate(f"{po} is in {cur} and there's no ECB rate for {on}: its goods have no dollar value yet")
            total = Money(int((Decimal(sum(foreign)) / rate.rate).quantize(Decimal(1), ROUND_HALF_EVEN)), USD)
            goods = total.split(foreign) if sum(foreign) else [Money(0, USD) for _ in foreign]
            fx[po] = {"currency": cur, "rate": str(rate.rate), "rateDate": rate.rate_date.isoformat(),
                      "basis": "invoice date" if prs[0]["invoice_date"] else "on board", "usd": _usd(total.minor)}
        for r, g in zip(prs, goods):
            key = f"{po}/{r['line_no']}"
            lines.append(Line(key, r["sku"], int(r["quantity"]), g,
                              int(r["volume_cm3"]) if r["volume_cm3"] is not None else None,
                              int(r["gross_g"]) if r["gross_g"] is not None else None, r["hts_code"], po))
            line_nos[key] = (po, int(r["line_no"]))
        if all(r["volume_cm3"] is None for r in prs):
            notes.append(f"{po} has no packing list: its lines have no volume or weight")
    return lines, line_nos, fx, notes


def _entries(db: Executor, s: dict) -> list[dict]:
    """The 7501s for the shipment that add up (the pipeline marked them extracted)."""
    return db.execute("""
        SELECT es.entry_number, es.detail, es.mpf_minor, es.hmf_minor
        FROM logistics.entry_summary es JOIN docs.document d ON d.id = es.document_id
        WHERE es.shipment_id = :s AND d.status = 'extracted' ORDER BY es.entry_number""", {"s": s["id"]})


def _costs(db: Executor, s: dict, lines: list[Line]) -> tuple[list[Cost], bool, list[str]]:
    notes: list[str] = []
    rows = db.execute("""
        SELECT kind, code, allocation, state, amount_minor, sku, htsno, po_number, source
        FROM logistics.cost_line WHERE shipment_id = :s AND state IN ('accrued', 'actual')
        ORDER BY id""", {"s": s["id"]})
    costs: list[Cost] = []
    for r in rows:
        if r["kind"] != "freight":
            continue
        free_time = str(r["source"]).startswith(FREE_TIME_SOURCE)
        costs.append(Cost(r["code"], "freight", r["allocation"], Money(int(r["amount_minor"]), USD), r["state"],
                          r["source"], booked=not (free_time and r["state"] == "accrued")))
    entries = _entries(db, s)
    if entries:
        htsnos = {ln.htsno for ln in lines}
        for e in entries:
            src = f"7501:{e['entry_number']}"
            for ln in _j(e["detail"])["lines"]:
                amount = Money.of(ln["duty"], USD)
                if not amount.minor:
                    continue
                if ln["htsno"] in htsnos:
                    costs.append(Cost("duty", "duty", "exact", amount, "actual", src, htsno=ln["htsno"]))
                else:
                    notes.append(f"{e['entry_number']} line {ln['lineNo']}: {ln['htsno']} is on no PO line; "
                                 "its duty is spread by value until the classification is settled")
                    costs.append(Cost("duty", "duty", "value", amount, "actual", src))
            for code in ("mpf", "hmf"):
                if int(e[f"{code}_minor"]):
                    costs.append(Cost(code, "fee", "value", Money(int(e[f"{code}_minor"]), USD), "actual", src))
        return costs, True, notes
    for r in rows:
        if r["kind"] == "freight":
            continue
        kind = "duty" if r["kind"] == "duty" else "fee"
        method = r["allocation"]
        sku = r["sku"]
        if method == "exact" and sku not in {ln.sku for ln in lines}:
            notes.append(f"duty accrued for {sku} is spread by value: the SKU is on no line now")
            method, sku = "value", None
        costs.append(Cost(r["code"], kind, method, Money(int(r["amount_minor"]), USD), r["state"], r["source"],
                          sku=sku, po_number=r["po_number"] if sku else None))
    if not any(c.kind == "duty" for c in costs):
        notes.append("no duty yet: neither an estimate nor the 7501")
    return costs, False, notes


def inputs(db: Executor, shipment_ref: str) -> tuple[dict, Inputs]:
    s = shipment(db, shipment_ref)
    lines, line_nos, fx, notes = _lines(db, s)
    costs, duty_final, cost_notes = _costs(db, s, lines)
    return s, Inputs(lines, line_nos, costs, duty_final, fx, notes + cost_notes)


# ---- a run ---------------------------------------------------------------------------------------

def _latest(db: Executor, shipment_id: int) -> dict | None:
    rows = db.execute("""SELECT * FROM costing.landed_cost_run WHERE shipment_id = :s
                         ORDER BY version DESC LIMIT 1""", {"s": shipment_id})
    return rows[0] if rows else None


def run(db: Executor, shipment_ref: str, *, reason: str) -> dict:
    """Compute the shipment's landed cost and keep it as a new version if anything changed."""
    s, inp = inputs(db, shipment_ref)
    result = landed_cost(inp.lines, inp.costs, duty_final=inp.duty_final)
    notes = inp.notes + result.notes
    h = inputs_hash(inp.lines, inp.costs, inp.duty_final)
    with db.transaction() as tx:
        tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": f"landed:{s['id']}"})
        latest = _latest(tx, s["id"])
        if latest is not None and latest["inputs_hash"] == h:
            return {"shipmentRef": s["shipment_ref"], "version": latest["version"], "basis": latest["basis"],
                    "changed": False}
        version = (latest["version"] if latest else 0) + 1
        run_id = tx.execute("""
            INSERT INTO costing.landed_cost_run (shipment_id, version, basis, reason, inputs_hash, goods_minor,
                freight_minor, duty_minor, fees_minor, total_minor, not_on_books_minor, fx, notes)
            VALUES (:s, :v, :b, :r, :h, :g, :f, :d, :fee, :t, :nob, :fx, :notes) RETURNING id""",
            {"s": s["id"], "v": version, "b": result.basis, "r": reason, "h": h,
             "g": result.total("goods").minor, "f": result.total("freight").minor, "d": result.total("duty").minor,
             "fee": result.total("fee").minor, "t": result.total().minor, "nob": result.not_on_books.minor,
             "fx": inp.fx, "notes": notes})[0]["id"]
        tx.execute("""
            INSERT INTO costing.landed_cost_allocation (run_id, line_key, po_number, line_no, sku, code, kind, method,
                                                        state, source, booked, amount_minor)
            SELECT :run, r.line_key, r.po_number, r.line_no, r.sku, r.code, r.kind, r.method, r.state, r.source,
                   r.booked, r.amount_minor
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(line_key text, po_number text, line_no int, sku text,
                code text, kind text, method text, state text, source text, booked boolean, amount_minor bigint)""",
            {"run": run_id, "rows": [
                {"line_key": a.line_key, "po_number": inp.line_nos[a.line_key][0],
                 "line_no": inp.line_nos[a.line_key][1], "sku": a.sku, "code": a.code, "kind": a.kind,
                 "method": a.method, "state": a.state, "source": a.source, "booked": a.booked,
                 "amount_minor": a.amount.minor} for a in result.allocations]})
        tx.execute("""
            INSERT INTO costing.landed_cost_unit (run_id, sku, units, goods_minor, freight_minor, duty_minor,
                                                  fees_minor, total_minor, per_unit, not_on_books_minor)
            SELECT :run, r.sku, r.units, r.goods_minor, r.freight_minor, r.duty_minor, r.fees_minor, r.total_minor,
                   r.per_unit, r.not_on_books_minor
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(sku text, units int, goods_minor bigint,
                freight_minor bigint, duty_minor bigint, fees_minor bigint, total_minor bigint, per_unit numeric,
                not_on_books_minor bigint)""",
            {"run": run_id, "rows": [
                {"sku": k.sku, "units": k.units, "goods_minor": k.goods.minor, "freight_minor": k.freight.minor,
                 "duty_minor": k.duty.minor, "fees_minor": k.fees.minor, "total_minor": k.total.minor,
                 "per_unit": str(k.per_unit), "not_on_books_minor": k.not_on_books.minor} for k in result.skus]})
    return {"shipmentRef": s["shipment_ref"], "version": version, "basis": result.basis, "changed": True,
            "total": _usd(result.total().minor), "notes": notes}


# ---- what comes out ------------------------------------------------------------------------------

def _run_dict(db: Executor, r: dict, *, lines: bool) -> dict:
    units = db.execute("SELECT * FROM costing.landed_cost_unit WHERE run_id = :r ORDER BY sku", {"r": r["id"]})
    out = {"version": r["version"], "basis": r["basis"], "reason": r["reason"],
           "createdAt": str(r["created_at"]), "goods": _usd(r["goods_minor"]), "freight": _usd(r["freight_minor"]),
           "duty": _usd(r["duty_minor"]), "fees": _usd(r["fees_minor"]), "total": _usd(r["total_minor"]),
           "notOnBooks": _usd(r["not_on_books_minor"]), "fx": _j(r["fx"]), "notes": _j(r["notes"]),
           "skus": [{"sku": u["sku"], "units": u["units"], "goods": _usd(u["goods_minor"]),
                     "freight": _usd(u["freight_minor"]), "duty": _usd(u["duty_minor"]), "fees": _usd(u["fees_minor"]),
                     "total": _usd(u["total_minor"]), "perUnit": str(Decimal(str(u["per_unit"])).quantize(
                         Decimal("0.0001"))), "notOnBooks": _usd(u["not_on_books_minor"])} for u in units]}
    if lines:
        out["allocations"] = [
            {"line": a["line_key"], "sku": a["sku"], "code": a["code"], "kind": a["kind"], "method": a["method"],
             "state": a["state"], "source": a["source"], "booked": a["booked"], "amount": _usd(a["amount_minor"])}
            for a in db.execute("""SELECT * FROM costing.landed_cost_allocation WHERE run_id = :r
                                   ORDER BY line_key, kind, code, source, id""", {"r": r["id"]})]
    return out


def shipment_view(db: Executor, shipment_ref: str, version: int | None = None) -> dict:
    s = shipment(db, shipment_ref)
    runs = db.execute("""SELECT * FROM costing.landed_cost_run WHERE shipment_id = :s
                         ORDER BY version DESC""", {"s": s["id"]})
    if not runs:
        raise NotFound(f"{s['shipment_ref']} has no landed cost yet")
    pick = runs[0] if version is None else next((r for r in runs if r["version"] == version), None)
    if pick is None:
        raise NotFound(f"{s['shipment_ref']} has no landed cost version {version}")
    return {"shipmentRef": s["shipment_ref"], "versions": [{"version": r["version"], "basis": r["basis"],
                                                             "total": _usd(r["total_minor"])} for r in runs],
            **_run_dict(db, pick, lines=True)}


def sku_history(db: Executor, sku: str) -> dict:
    """Every version of the SKU's landed cost, per shipment, newest first."""
    rows = db.execute("""
        SELECT s.shipment_ref, r.version, r.basis, r.reason, r.created_at, u.*
        FROM costing.landed_cost_unit u
        JOIN costing.landed_cost_run r ON r.id = u.run_id
        JOIN logistics.shipment s ON s.id = r.shipment_id
        WHERE u.sku = :sku ORDER BY r.created_at DESC, s.shipment_ref, r.version DESC""", {"sku": sku})
    if not rows:
        raise NotFound(f"{sku} has no landed cost yet")
    return {"sku": sku, "history": [
        {"shipmentRef": r["shipment_ref"], "version": r["version"], "basis": r["basis"], "reason": r["reason"],
         "createdAt": str(r["created_at"]), "units": r["units"],
         "perUnit": str(Decimal(str(r["per_unit"])).quantize(Decimal("0.0001"))),
         "goods": _usd(r["goods_minor"]), "freight": _usd(r["freight_minor"]), "duty": _usd(r["duty_minor"]),
         "fees": _usd(r["fees_minor"]), "total": _usd(r["total_minor"]), "notOnBooks": _usd(r["not_on_books_minor"])}
        for r in rows]}


__all__ = ["ESTIMATE", "FINAL", "NoRate", "Result", "inputs", "run", "shipment_view", "sku_history"]
