"""Run the three-way match for one PO and keep its results, variances and exceptions.

SQL gathers the three documents per PO line (the PO lines with their confirmed SKU mapping,
the current receipt versions added up per SKU, the commercial invoice lines); the pure
engine in `truemargin/matching/engine.py` decides. All of it happens in one transaction
that first locks the PO row, so two triggers for the same PO (a receipt event and a person
pressing "match") run one after the other.

Idempotency:

    inputs of every line hash to the same as the PO's latest run   -> nothing is written
    a line's inputs changed                                        -> a new result version for that
                                                                      line; the old one stays, superseded
    a line's inputs did not change                                 -> its current result is kept as is

A variance outside tolerance raises (or updates) one exception keyed `match:{po}:{line}:{kind}`.
A variance that is gone after a re-match clears the exception it raised, if nobody has picked
it up yet; if it comes back, the same exception is reopened.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date

from db.executor import Executor
from db.purchasing_repo import NotFound
from truemargin.matching import engine
from truemargin.matching.engine import InvoiceLine, LineInputs, LineResult, PoLine, Received, Variance
from truemargin.matching.rates import STUB_RATES, RateProvider
from truemargin.matching.tolerance import TOLERANCES, Tolerances
from truemargin.money import Money
from truemargin.receiving import sku_map

RAISED_BY = "match-engine"
OWNER = "ap_clerk"
CLOSED_FOR_RECEIVING = ("received", "closed")


def _d(v) -> date | None:
    if v is None:
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _norm(code: str) -> str:
    return (code or "").strip().upper()


# ---- the three documents ------------------------------------------------------------------------

def _header(db: Executor, po_number: str, lock: bool) -> dict:
    rows = db.execute(f"""
        SELECT p.id, p.po_number, s.code AS supplier_code, p.currency, p.incoterm, p.status, p.order_date
        FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
        WHERE p.po_number = :p {'FOR UPDATE OF p' if lock else ''}""", {"p": po_number})
    if not rows:
        raise NotFound(f"{po_number} is not a PO we issued")
    return rows[0]


def _po_lines(db: Executor, hdr: dict) -> list[PoLine]:
    """PO lines with the confirmed SKU mapping (day 4) and the line's match mode."""
    rows = db.execute("""
        SELECT l.line_no, i.code AS item_code, l.quantity, l.unit_price_minor, k.sku AS mapped_sku,
               m.base_per_uom, coalesce(lp.mode, 'three_way') AS mode
        FROM purchasing.po_line l
        JOIN master.supplier_item i ON i.id = l.supplier_item_id
        LEFT JOIN master.sku_mapping m ON m.supplier_item_id = i.id AND m.retired_at IS NULL
        LEFT JOIN master.sku k ON k.id = m.sku_id
        LEFT JOIN matching.line_policy lp ON lp.po_number = :po AND lp.line_no = l.line_no
        WHERE l.po_id = :id ORDER BY l.line_no""", {"id": hdr["id"], "po": hdr["po_number"]})
    out = []
    for r in rows:
        code = _norm(r["item_code"])
        # Day 4's confirmed mapping first; the running example's fixed table (day 11 stub) until one exists.
        sku = r["mapped_sku"] or sku_map.sku_for(hdr["supplier_code"], code) or f"UNMAPPED:{code}"
        per = int(r["base_per_uom"] or 1)
        out.append(PoLine(po_number=hdr["po_number"], line_no=int(r["line_no"]), supplier_code=hdr["supplier_code"],
                          item_code=code, sku=sku, ordered=int(r["quantity"]) * per,
                          unit_price=Money(int(r["unit_price_minor"]), hdr["currency"]), base_per_uom=per,
                          mode=r["mode"], incoterm=hdr["incoterm"]))
    return out


def _received(db: Executor, po_number: str) -> dict[str, Received]:
    """Current receipt versions only, added up per SKU (the day 11 view), with their ids."""
    totals = db.execute("""
        SELECT sku, received, damaged, last_received_on FROM inventory.received_by_sku WHERE po_number = :p""",
        {"p": po_number})
    refs = db.execute("""
        SELECT l.sku, r.external_task_id, r.version FROM inventory.receipt r
        JOIN inventory.receipt_line l ON l.receipt_id = r.id
        WHERE r.po_number = :p AND r.is_current ORDER BY r.received_on, r.external_task_id""", {"p": po_number})
    out = {}
    for t in totals:
        ids = tuple((r["external_task_id"], int(r["version"])) for r in refs if r["sku"] == t["sku"])
        out[t["sku"]] = Received(int(t["received"]), int(t["damaged"]), ids, _d(t["last_received_on"]))
    return out


def _invoice_lines(db: Executor, hdr: dict) -> list[InvoiceLine]:
    """Every commercial invoice line billed against this PO, from documents that did not fail."""
    rows = db.execute("""
        SELECT ci.document_id, ci.invoice_number, ci.invoice_date, ci.currency, d.status,
               l.line_no, l.item_code, l.quantity, l.unit_price_minor, l.amount_minor
        FROM docs.commercial_invoice ci
        JOIN docs.document d ON d.id = ci.document_id
        JOIN docs.commercial_invoice_line l ON l.document_id = ci.document_id
        WHERE (ci.purchase_order_id = :id OR (ci.purchase_order_id IS NULL AND ci.po_number = :po))
          AND d.status <> 'failed'
        ORDER BY ci.invoice_date NULLS LAST, ci.document_id, l.line_no""",
        {"id": hdr["id"], "po": hdr["po_number"]})
    return [InvoiceLine(document_id=int(r["document_id"]), invoice_number=r["invoice_number"], line_no=int(r["line_no"]),
                        item_code=_norm(r["item_code"]), quantity=int(r["quantity"]),
                        unit_price=Money(int(r["unit_price_minor"]), r["currency"].strip()),
                        amount=Money(int(r["amount_minor"]), r["currency"].strip()),
                        invoice_date=_d(r["invoice_date"]), status=r["status"]) for r in rows]


def _recent(db: Executor, supplier_code: str, po_number: str) -> list[date]:
    """Dates of this supplier's quantity variances on other POs, as currently believed."""
    rows = db.execute("""
        SELECT occurred_on FROM matching.current_variance
        WHERE supplier_code = :s AND po_number <> :p AND kind IN ('quantity_short', 'quantity_over')""",
        {"s": supplier_code, "p": po_number})
    return [_d(r["occurred_on"]) for r in rows]


def _shipment_ref(db: Executor, po_id: int) -> str | None:
    rows = db.execute("""SELECT s.shipment_ref FROM logistics.shipment s JOIN logistics.shipment_po sp
                         ON sp.shipment_id = s.id WHERE sp.purchase_order_id = :p""", {"p": po_id})
    return rows[0]["shipment_ref"] if len(rows) == 1 else None


# ---- matching ----------------------------------------------------------------------------------

class Planned:
    """A line's result with the inputs it came from and their hash."""

    def __init__(self, result: LineResult, inputs: dict, inputs_hash: str, document_id: int | None):
        self.result, self.inputs, self.hash, self.document_id = result, inputs, inputs_hash, document_id


def plan(db: Executor, hdr: dict, rates: RateProvider = STUB_RATES, tol: Tolerances = TOLERANCES) -> list[Planned]:
    """Match every line of the PO (no writes)."""
    lines = _po_lines(db, hdr)
    received = _received(db, hdr["po_number"])
    invoices = _invoice_lines(db, hdr)
    closed = hdr["status"] in CLOSED_FOR_RECEIVING
    stored_recent = _recent(db, hdr["supplier_code"], hdr["po_number"])
    run_recent: list[date] = []
    claimed: set[str] = set()
    out: list[Planned] = []
    for po in lines:
        if po.item_code in claimed:
            billed: tuple[InvoiceLine, ...] = ()       # a second line with the same item: the first one took the billing
        else:
            billed = tuple(i for i in invoices if i.item_code == po.item_code)
            claimed.add(po.item_code)
        inp = LineInputs(po=po, invoices=billed, received=received.get(po.sku), receiving_closed=closed,
                         recent=tuple(stored_recent + run_recent), order_date=_d(hdr["order_date"]))
        res = engine.match_line(inp, rates, tol)
        run_recent.extend(v.occurred_on for v in res.variances if v.kind in engine.QUANTITY_KINDS)
        body = engine.inputs_json(inp)
        out.append(Planned(res, body, engine.inputs_hash(body, tol, rates),
                           billed[0].document_id if billed else None))
    ordered_codes = {po.item_code for po in lines}
    for code in sorted({i.item_code for i in invoices} - ordered_codes):
        extra = tuple(i for i in invoices if i.item_code == code)
        sku = sku_map.sku_for(hdr["supplier_code"], code) or f"UNMAPPED:{code}"
        res = engine.not_on_po(hdr["po_number"], hdr["supplier_code"], sku, extra)
        body = {"notOnPo": [i.as_json() for i in extra]}
        out.append(Planned(res, body, engine.inputs_hash(body, tol, rates), extra[0].document_id))
    return out


def _run_hash(planned: list[Planned]) -> str:
    blob = "\n".join(sorted(f"{p.result.line_key}:{p.hash}" for p in planned))
    return hashlib.sha256(blob.encode()).hexdigest()


def run(db: Executor, po_number: str, *, trigger: str, triggered_by: str, rates: RateProvider = STUB_RATES,
        tol: Tolerances = TOLERANCES) -> dict:
    """Match the PO, store what changed, raise and clear exceptions. Safe to call any number of times."""
    po_number = po_number.strip().upper()
    with db.transaction() as tx:
        hdr = _header(tx, po_number, lock=True)
        planned = plan(tx, hdr, rates, tol)
        run_hash = _run_hash(planned)
        last = tx.execute("""SELECT id, inputs_hash FROM matching.match_run WHERE po_number = :p
                             ORDER BY id DESC LIMIT 1""", {"p": po_number})
        if last and last[0]["inputs_hash"] == run_hash:
            return {"poNumber": po_number, "runId": last[0]["id"], "outcome": "unchanged", "linesChanged": 0,
                    "exceptionsRaised": [], "exceptionsCleared": [], "lines": _line_summaries(tx, po_number)}

        current = {(_line_key(r["line_no"], r["item_code"])): r for r in tx.execute("""
            SELECT id, line_no, item_code, inputs_hash FROM matching.match_result
            WHERE po_number = :p AND is_current""", {"p": po_number})}
        changed = [p for p in planned if current.get(p.result.line_key, {}).get("inputs_hash") != p.hash]
        gone = [r for k, r in current.items() if k not in {p.result.line_key for p in planned}]
        run_id = tx.execute("""
            INSERT INTO matching.match_run (po_number, inputs_hash, trigger, triggered_by, tolerances, rates,
                                            lines_changed)
            VALUES (:p, :h, :t, :by, CAST(:tol AS jsonb), CAST(:rates AS jsonb), :n) RETURNING id""",
            {"p": po_number, "h": run_hash, "t": trigger, "by": triggered_by, "tol": tol.as_json(),
             "rates": rates.describe(), "n": len(changed) + len(gone)})[0]["id"]
        ship = _shipment_ref(tx, hdr["id"])
        raised: list[str] = []
        cleared: list[str] = []
        for p in changed:
            old = current.get(p.result.line_key)
            if old:
                tx.execute("UPDATE matching.match_result SET is_current = false WHERE id = :id", {"id": old["id"]})
            rid = _insert_result(tx, run_id, p)
            if old:
                tx.execute("UPDATE matching.match_result SET superseded_by = :n WHERE id = :o",
                           {"n": rid, "o": old["id"]})
            keep = set()
            for v in p.result.variances:
                exc_id = None
                if not v.within_tolerance:
                    exc_id, new = _raise(tx, p, v, run_id, ship, tol, rates)
                    keep.add(_exception_key(po_number, p.result.line_key, v.kind))
                    if new:
                        raised.append(_exception_key(po_number, p.result.line_key, v.kind))
                _insert_variance(tx, rid, p.result, v, exc_id)
            cleared += _clear(tx, po_number, p.result.line_key, keep, run_id)
        for r in gone:
            tx.execute("UPDATE matching.match_result SET is_current = false WHERE id = :id", {"id": r["id"]})
            cleared += _clear(tx, po_number, _line_key(r["line_no"], r["item_code"]), set(), run_id)
        return {"poNumber": po_number, "runId": run_id, "outcome": "changed" if current else "new",
                "linesChanged": len(changed) + len(gone), "exceptionsRaised": raised, "exceptionsCleared": cleared,
                "lines": _line_summaries(tx, po_number)}


def _line_key(line_no, item_code: str) -> str:
    return str(line_no) if line_no is not None else f"x-{item_code}"


def _exception_key(po_number: str, line_key: str, kind: str) -> str:
    return f"match:{po_number}:{line_key}:{kind}"


def _insert_result(db: Executor, run_id: int, p: Planned) -> int:
    r = p.result
    return db.execute("""
        INSERT INTO matching.match_result (run_id, po_number, line_no, item_code, sku, supplier_code, mode, status,
            currency, ordered, received, damaged, invoiced, invoiced_minor, payable_quantity, payable_minor,
            disputed_minor, accepted_unbilled, notes, inputs_hash, inputs)
        VALUES (:run, :po, :line, :item, :sku, :sup, :mode, :status, :cur, :ordered, :rec, :dmg, :inv, :inv_m,
                :pq, :pay, :disp, :extra, CAST(:notes AS jsonb), :h, CAST(:inputs AS jsonb))
        RETURNING id""",
        {"run": run_id, "po": r.po_number, "line": r.line_no, "item": r.item_code, "sku": r.sku,
         "sup": r.supplier_code, "mode": r.mode, "status": r.status, "cur": r.currency, "ordered": r.ordered,
         "rec": r.received, "dmg": r.damaged, "inv": r.invoiced, "inv_m": r.invoiced_amount.minor,
         "pq": r.payable_quantity, "pay": r.payable.minor, "disp": r.disputed.minor, "extra": r.accepted_unbilled,
         "notes": list(r.notes), "h": p.hash, "inputs": p.inputs})[0]["id"]


def _insert_variance(db: Executor, result_id: int, r: LineResult, v: Variance, exception_id: int | None) -> None:
    db.execute("""
        INSERT INTO matching.variance (result_id, variance_key, kind, supplier_code, quantity, amount_minor, currency,
            amount_usd_minor, percent_bp, direction, within_tolerance, rule, reason, occurred_on, exception_id)
        VALUES (:r, :key, :kind, :sup, :q, :amt, :cur, :usd, :bp, :dir, :within, :rule, :reason, :on, :exc)""",
        {"r": result_id, "key": v.key(r.po_number, r.line_key), "kind": v.kind, "sup": r.supplier_code,
         "q": v.quantity, "amt": v.amount.minor, "cur": v.amount.currency,
         "usd": v.amount_usd.minor if v.amount_usd else None, "bp": v.percent_bp, "dir": v.direction,
         "within": v.within_tolerance, "rule": v.rule, "reason": v.reason, "on": v.occurred_on, "exc": exception_id})


def _title(r: LineResult, v: Variance) -> str:
    pct = f", {v.percent_bp // 100}.{v.percent_bp % 100:02d}%" if v.percent_bp is not None else ""
    money = f" ({v.amount}{pct})"
    what = {
        "quantity_short": f"{v.quantity} {r.sku} billed but not received",
        "quantity_over": f"{v.quantity} {r.sku} received over the invoice",
        "billed_over_order": f"{v.quantity} {r.sku} billed over the order",
        "price": f"{r.sku} invoiced {'above' if v.direction == 'invoice_above_po' else 'below'} the PO price",
        "currency": f"{r.sku} invoiced in another currency than the PO",
        "not_on_po": f"{v.quantity} x {r.item_code} billed but not on the PO",
    }[v.kind]
    return f"{what}, {r.po_number}{money}"


def _raise(db: Executor, p: Planned, v: Variance, run_id: int, ship: str | None, tol: Tolerances,
           rates: RateProvider) -> tuple[int, bool]:
    r = p.result
    key = _exception_key(r.po_number, r.line_key, v.kind)
    evidence = {"varianceKey": v.key(r.po_number, r.line_key), "variance": v.as_json(), "line": r.as_json(),
                "inputs": p.inputs, "tolerances": tol.as_json(), "rates": rates.describe(), "runId": run_id}
    got = db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, supplier_code, po_number,
                                   shipment_ref, document_id, amount_minor, currency, evidence, raised_by)
        VALUES (:key, :type, 'matching', 'open', :owner, :title, :sup, :po, :ship, :doc, :amt, :cur,
                CAST(:ev AS jsonb), :by)
        ON CONFLICT (exception_key) DO UPDATE
            SET status = 'open', title = EXCLUDED.title, amount_minor = EXCLUDED.amount_minor,
                currency = EXCLUDED.currency, document_id = EXCLUDED.document_id, evidence = EXCLUDED.evidence
            WHERE ops.exception.status = 'open'
               OR (ops.exception.status = 'resolved' AND ops.exception.evidence ? 'clearedByMatch')
        RETURNING id, (xmax = 0) AS inserted""",
        {"key": key, "type": f"match.{v.kind}", "owner": OWNER, "title": _title(r, v), "sup": r.supplier_code,
         "po": r.po_number, "ship": ship, "doc": p.document_id, "amt": v.amount.minor, "cur": v.amount.currency,
         "ev": evidence, "by": RAISED_BY})
    if got:
        return int(got[0]["id"]), bool(got[0]["inserted"])
    # A person has it (or closed it): leave it as they left it, and point the variance at it.
    return int(db.execute("SELECT id FROM ops.exception WHERE exception_key = :k", {"k": key})[0]["id"]), False


def _clear(db: Executor, po_number: str, line_key: str, keep: set[str], run_id: int) -> list[str]:
    """Open match exceptions of this line whose variance is gone: resolved, with the run that cleared them."""
    prefix = f"match:{po_number}:{line_key}:"
    out = []
    for row in db.execute("""SELECT exception_key FROM ops.exception
                             WHERE left(exception_key, length(:p)) = :p AND status = 'open'""", {"p": prefix}):
        key = row["exception_key"]
        if key in keep:
            continue
        db.execute("""
            UPDATE ops.exception SET status = 'resolved',
                   evidence = evidence || CAST(:c AS jsonb)
            WHERE exception_key = :k AND status = 'open'""",
            {"k": key, "c": {"clearedByMatch": {"runId": run_id,
                                                "reason": "the variance is not there after a re-match"}}})
        out.append(key)
    return out


# ---- reading -------------------------------------------------------------------------------------

def _line_summaries(db: Executor, po_number: str) -> list[dict]:
    results = db.execute("""
        SELECT id, line_no, item_code, sku, mode, status, currency, ordered, received, damaged, invoiced,
               invoiced_minor, payable_quantity, payable_minor, disputed_minor, accepted_unbilled, notes, run_id
        FROM matching.match_result WHERE po_number = :p AND is_current
        ORDER BY line_no NULLS LAST, item_code""", {"p": po_number})
    out = []
    for r in results:
        vs = db.execute("""
            SELECT v.variance_key, v.kind, v.quantity, v.amount_minor, v.currency, v.amount_usd_minor, v.percent_bp,
                   v.direction, v.within_tolerance, v.rule, v.reason, v.occurred_on::text AS occurred_on,
                   e.exception_key, e.status AS exception_status
            FROM matching.variance v LEFT JOIN ops.exception e ON e.id = v.exception_id
            WHERE v.result_id = :r ORDER BY v.id""", {"r": r["id"]})
        notes = r["notes"] if isinstance(r["notes"], list) else json.loads(r["notes"])
        cur = r["currency"].strip()
        out.append({
            "lineNo": r["line_no"], "itemCode": r["item_code"], "sku": r["sku"], "mode": r["mode"],
            "status": r["status"], "currency": cur, "ordered": r["ordered"], "received": r["received"],
            "damaged": r["damaged"], "invoiced": r["invoiced"],
            "invoicedAmount": str(Money(int(r["invoiced_minor"]), cur)),
            "payableQuantity": r["payable_quantity"], "payable": str(Money(int(r["payable_minor"]), cur)),
            "disputed": str(Money(int(r["disputed_minor"]), cur)), "acceptedUnbilled": r["accepted_unbilled"],
            "notes": notes, "runId": r["run_id"],
            "variances": [{
                "varianceKey": v["variance_key"], "kind": v["kind"], "quantity": v["quantity"],
                "amount": str(Money(int(v["amount_minor"]), v["currency"].strip())),
                "amountUsd": None if v["amount_usd_minor"] is None else str(Money(int(v["amount_usd_minor"]), "USD")),
                "percentBp": v["percent_bp"], "direction": v["direction"], "withinTolerance": v["within_tolerance"],
                "rule": v["rule"], "reason": v["reason"], "occurredOn": v["occurred_on"],
                "exceptionKey": v["exception_key"], "exceptionStatus": v["exception_status"]} for v in vs]})
    return out


def current(db: Executor, po_number: str) -> dict:
    """What the PO's lines stand at now, with totals per currency. NotFound if the PO is not ours."""
    po_number = po_number.strip().upper()
    _header(db, po_number, lock=False)
    lines = _line_summaries(db, po_number)
    totals = db.execute("""
        SELECT currency, sum(invoiced_minor)::bigint AS invoiced, sum(payable_minor)::bigint AS payable,
               sum(disputed_minor)::bigint AS disputed
        FROM matching.match_result WHERE po_number = :p AND is_current GROUP BY currency ORDER BY currency""",
        {"p": po_number})
    last = db.execute("""SELECT id, trigger, triggered_by, created_at::text AS at FROM matching.match_run
                         WHERE po_number = :p ORDER BY id DESC LIMIT 1""", {"p": po_number})
    open_lines = [ln for ln in lines if ln["status"] not in ("matched",)]
    return {"poNumber": po_number, "matched": bool(lines) and not open_lines,
            "lastRun": last[0] if last else None, "lines": lines,
            "totals": [{"currency": t["currency"].strip(),
                        "invoiced": str(Money(int(t["invoiced"]), t["currency"].strip())),
                        "payable": str(Money(int(t["payable"]), t["currency"].strip())),
                        "disputed": str(Money(int(t["disputed"]), t["currency"].strip()))} for t in totals]}


def set_mode(db: Executor, po_number: str, line_no: int, mode: str, reason: str, set_by: str) -> None:
    """A person decides that a line is matched two-way (no receipt expected), or back to three-way."""
    db.execute("""
        INSERT INTO matching.line_policy (po_number, line_no, mode, reason, set_by)
        VALUES (:p, :l, :m, :r, :by)
        ON CONFLICT (po_number, line_no) DO UPDATE
            SET mode = EXCLUDED.mode, reason = EXCLUDED.reason, set_by = EXCLUDED.set_by, set_at = now()""",
        {"p": po_number, "l": line_no, "m": mode, "r": reason, "by": set_by})


def variance(db: Executor, variance_key: str) -> dict | None:
    """The current variance with this stable key (day 13 drafts the debit note from it)."""
    rows = db.execute("""
        SELECT v.id, v.variance_key, v.kind, v.quantity, v.amount_minor, v.currency, v.amount_usd_minor,
               v.percent_bp, v.within_tolerance, v.reason, v.occurred_on::text AS occurred_on, v.supplier_code,
               r.po_number, r.line_no, r.sku, r.item_code, r.inputs, e.id AS exception_id, e.exception_key,
               e.status AS exception_status
        FROM matching.current_variance v
        JOIN matching.match_result r ON r.id = v.result_id
        LEFT JOIN ops.exception e ON e.id = v.exception_id
        WHERE v.variance_key = :k""", {"k": variance_key})
    return rows[0] if rows else None
