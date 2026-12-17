"""Freight quotes, what is accrued at departure and at the empty's return, and the forwarder's bill (day 9).

The profit report can't wait for the freight bill: the bill comes weeks after the goods are on
the water, sometimes after they're sold. So the shipment is accrued the day it's loaded, at
the quote and the day 8 duty estimate, and the books carry that estimate until the bill (and
the 7501) replace it. Demurrage and detention are accrued per container when its empty comes
back, from the terminal's dates.

Each accrual is kept with the very event it produced (logistics.cost_accrual), so a trigger that
fires twice sends the same event again and day 17's ledger posts it once.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from db import documents_repo, duty_repo
from db import tracking_repo as trk
from db import tracking_service
from db.executor import Executor
from db.tracking_repo import NotFound, shipment
from truemargin.bda import Extraction
from truemargin.freight import bill as fb
from truemargin.freight.charges import BY_CODE
from truemargin.freight.quote import Quote, QuoteLine, estimate
from truemargin.invoices import Check
from truemargin.logistics.milestones import Milestone
from truemargin.money import Money

EVENT_SOURCE = "truemargin"
LOADED_ON_BOARD = "Loaded On Board"
COSTS_ACCRUED = "Costs Accrued"
FREIGHT_BILLED = "Freight Billed"
USD = "USD"
ARN = re.compile(r"^arn:aws:(iam|sts)::\d{12}:")
LANE = re.compile(r"^[A-Z]{5}-[A-Z]{5}$")


class Invalid(ValueError):
    pass


class NoQuote(LookupError):
    """No quote prices this shipment: the accrual waits for a person to load one."""


def _j(v):
    return json.loads(v) if isinstance(v, str) else v


def _d(v) -> date | None:
    return None if v is None else date.fromisoformat(str(v)[:10])


def _pg_array(values) -> str:
    """A text[] literal; the Data API takes no array parameters. Values here are codes and
    container numbers, letters and digits only."""
    return "{" + ",".join(sorted(values)) + "}"


def _usd(minor: int) -> str:
    return str(Money(int(minor), USD).as_decimal())


# ---- quotes and the estimate ----------------------------------------------------------------

def quote_from_body(ref: str, body: dict) -> Quote:
    try:
        lines = tuple(QuoteLine(ln["code"], Money.of(str(ln["amount"]), body.get("currency", USD)), ln["basis"],
                                int(ln.get("days", 0))) for ln in body["lines"])
        q = Quote(ref, str(body["forwarder"]).strip(), str(body["lane"]).upper(), str(body["containerType"]).upper(),
                  date.fromisoformat(body["validFrom"]), date.fromisoformat(body["validTo"]), lines)
    except (KeyError, TypeError, ValueError) as e:
        raise Invalid(f"quote {ref}: {e}") from e
    if not q.forwarder or not LANE.match(q.lane) or q.valid_to < q.valid_from or not q.lines:
        raise Invalid(f"quote {ref} needs a forwarder, a lane like CNYTN-USNWK, a validity window and lines")
    if len({ln.code for ln in q.lines}) != len(q.lines):
        raise Invalid(f"quote {ref} prices a charge twice")
    return q


def store_quote(db: Executor, q: Quote, *, by: str) -> bool:
    """Keep a quote as the forwarder sent it. True when new; a quote reference is never reused."""
    if not ARN.match(by or ""):
        raise Invalid("a quote is stored with the signed caller's ARN")
    lines = [{"code": ln.code, "amount": str(ln.amount.as_decimal()), "basis": ln.basis, "days": ln.days}
             for ln in q.lines]
    existing = db.execute("SELECT lines, valid_from, valid_to FROM logistics.freight_quote WHERE quote_ref = :r",
                          {"r": q.ref})
    if existing:
        if _j(existing[0]["lines"]) != lines or _d(existing[0]["valid_to"]) != q.valid_to:
            raise Invalid(f"quote {q.ref} is already stored with other lines; a new quote gets a new reference")
        return False
    db.execute("""INSERT INTO logistics.freight_quote (quote_ref, forwarder, lane, container_type, valid_from, valid_to,
                                                       lines, stored_by)
                  VALUES (:r, :f, :lane, :ct, :vf, :vt, :lines, :by)""",
               {"r": q.ref, "f": q.forwarder, "lane": q.lane, "ct": q.container_type, "vf": q.valid_from,
                "vt": q.valid_to, "lines": lines, "by": by})
    return True


def _quote_from_row(r: dict) -> Quote:
    return Quote(r["quote_ref"], r["forwarder"], r["lane"], r["container_type"], _d(r["valid_from"]),
                 _d(r["valid_to"]), tuple(QuoteLine(ln["code"], Money.of(ln["amount"], USD), ln["basis"], ln["days"])
                                          for ln in _j(r["lines"])))


def quote_for(db: Executor, s: dict, sailing: date, quote_ref: str | None = None) -> Quote:
    """The quote named, else the forwarder's quote for this equipment valid on the sailing date
    (the newest one if several), else the newest for the equipment (the estimate says it expired)."""
    if quote_ref:
        rows = db.execute("SELECT * FROM logistics.freight_quote WHERE quote_ref = :r", {"r": quote_ref})
        if not rows:
            raise NotFound(f"quote {quote_ref} not found")
        return _quote_from_row(rows[0])
    rows = db.execute("""SELECT * FROM logistics.freight_quote WHERE forwarder = :f AND container_type = :ct
                         ORDER BY (:on BETWEEN valid_from AND valid_to) DESC, valid_from DESC, id DESC LIMIT 1""",
                      {"f": s["forwarder"], "ct": s["container_type"], "on": sailing})
    if not rows:
        raise NoQuote(f"no {s['container_type']} quote from {s['forwarder']} for {s['shipment_ref']}")
    return _quote_from_row(rows[0])


def _sailing(db: Executor, s: dict) -> date:
    if s.get("etd"):
        return _d(s["etd"])
    raise Invalid(f"{s['shipment_ref']} has no ETD to pick a quote for")


def _containers(db: Executor, s: dict) -> int:
    boxes = trk.containers(db, s["shipment_ref"])
    return len(boxes) or int(s.get("container_count") or 1)


def estimate_freight(db: Executor, shipment_ref: str, *, quote_ref: str | None = None) -> dict:
    """Price the shipment from the quote and keep it as the current estimate (the previous one
    is superseded, not changed)."""
    s = shipment(db, shipment_ref)
    sailing = _sailing(db, s)
    q = quote_for(db, s, sailing, quote_ref)
    est = estimate(q, containers=_containers(db, s), container_type=s["container_type"], sailing=sailing)
    with db.transaction() as tx:
        tx.execute("""UPDATE logistics.cost_line SET state = 'superseded'
                      WHERE shipment_id = :s AND state = 'estimate' AND kind = 'freight'""", {"s": s["id"]})
        for ln in est.lines:
            tx.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation, quantity,
                                                           amount_minor, source)
                          VALUES (:s, 'estimate', 'freight', :code, :alloc, :q, :amt, :src)""",
                       {"s": s["id"], "code": ln.code, "alloc": BY_CODE[ln.code].allocation, "q": ln.quantity,
                        "amt": ln.amount.minor, "src": f"quote:{q.ref}"})
    return {"shipmentRef": shipment_ref, "quoteRef": q.ref, "total": str(est.total.as_decimal()),
            "lines": [ln.as_dict() for ln in est.lines], "notes": est.notes}


# ---- the departure accrual -------------------------------------------------------------------

def _loaded_on(db: Executor, shipment_ref: str) -> date | None:
    days = []
    for c in trk.containers(db, shipment_ref):
        r = trk.track(db, c.id).reached().get(Milestone.LOADED)
        if r and r.at:
            days.append(tracking_service.local_day(r.at))
    return min(days) if days else None


def loaded_on_board_detail(db: Executor, s: dict, on_board: date) -> dict:
    """Day 17's Loaded On Board: per PO, the goods (the factory's invoice, else the PO), the
    deposit the PO asks for, and the invoice date the balance is converted at."""
    rows = db.execute("""
        SELECT po.id, po.po_number, po.currency, po.total_minor, sup.code AS supplier_code,
               (SELECT amount_minor FROM purchasing.po_payment_term t WHERE t.po_id = po.id AND t.kind = 'deposit'
                ORDER BY seq LIMIT 1) AS deposit_minor,
               ci.total_minor AS invoice_minor, ci.invoice_date
        FROM logistics.shipment_po sp
        JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
        JOIN master.supplier sup ON sup.id = po.supplier_id
        LEFT JOIN LATERAL (SELECT total_minor, invoice_date FROM docs.commercial_invoice c
                           WHERE c.purchase_order_id = po.id ORDER BY c.document_id DESC LIMIT 1) ci ON true
        WHERE sp.shipment_id = :s ORDER BY po.po_number""", {"s": s["id"]})
    pos = []
    for r in rows:
        cur = r["currency"]
        p = {"po_number": r["po_number"], "supplier_code": r["supplier_code"], "currency": cur,
             "goods_value": str(Money(int(r["invoice_minor"] if r["invoice_minor"] is not None else r["total_minor"]),
                                      cur).as_decimal())}
        if r["deposit_minor"] is not None:
            p["deposit"] = str(Money(int(r["deposit_minor"]), cur).as_decimal())
        if cur != USD:
            p["rate_date"] = (_d(r["invoice_date"]) or on_board).isoformat()
        pos.append(p)
    bl = s.get("hbl_number") or s.get("mbl_number") or s["booking_number"]
    return {"event_id": f"bl:{bl}", "shipment_ref": s["shipment_ref"], "bl_number": bl,
            "on_board_date": on_board.isoformat(), "pos": pos}


@dataclass(frozen=True)
class Accrual:
    events: list[dict]
    lines: int
    notes: list[str]


def _keep_event(tx: Executor, s: dict, detail_type: str, detail: dict) -> dict:
    """Insert the event once; afterwards always answer with the stored one."""
    tx.execute("""INSERT INTO logistics.cost_accrual (event_id, shipment_id, detail_type, detail)
                  VALUES (:e, :s, :t, :d) ON CONFLICT (event_id) DO NOTHING""",
               {"e": detail["event_id"], "s": s["id"], "t": detail_type, "d": detail})
    row = tx.execute("SELECT detail_type, detail FROM logistics.cost_accrual WHERE event_id = :e",
                     {"e": detail["event_id"]})[0]
    return {"Source": EVENT_SOURCE, "DetailType": row["detail_type"], "Detail": _j(row["detail"])}


def accrue_departure(db: Executor, shipment_ref: str, *, on: date | None = None) -> Accrual:
    """At loading: title passes (Loaded On Board) and the landed costs are accrued (Costs Accrued)
    at the freight estimate and the departure duty estimate. Runs once; a second call answers
    with the events it produced the first time."""
    s = shipment(db, shipment_ref)
    stored = db.execute("""SELECT detail_type, detail FROM logistics.cost_accrual WHERE shipment_id = :s
                           AND (detail_type = 'Loaded On Board' OR event_id = :e) ORDER BY id""",
                        {"s": s["id"], "e": f"accrual:{shipment_ref}:departure"})
    if any(_j(r["detail"])["event_id"] == f"accrual:{shipment_ref}:departure" for r in stored):
        return Accrual([{"Source": EVENT_SOURCE, "DetailType": r["detail_type"], "Detail": _j(r["detail"])}
                        for r in stored], 0, ["already accrued"])
    on_board = _loaded_on(db, shipment_ref) or on
    if on_board is None:
        raise Invalid(f"{shipment_ref} has no loaded-on-board date yet")
    notes: list[str] = []
    est_lines = db.execute("""SELECT * FROM logistics.cost_line WHERE shipment_id = :s AND state = 'estimate'
                              AND kind = 'freight' ORDER BY id""", {"s": s["id"]})
    if not est_lines:
        estimate_freight(db, shipment_ref)          # raises NoQuote: the accrual waits for a quote
        est_lines = db.execute("""SELECT * FROM logistics.cost_line WHERE shipment_id = :s AND state = 'estimate'
                                  AND kind = 'freight' ORDER BY id""", {"s": s["id"]})
    duty_row = duty_repo.latest_estimate(db, shipment_ref)
    if duty_row is None:
        notes.append("no duty estimate: duty is accrued when the 7501 arrives")
    elif not duty_row["complete"]:
        notes.append("the duty estimate has unpriced lines: the accrual is short by their duty")
    freight = sum(int(r["amount_minor"]) for r in est_lines)
    detail = {"event_id": f"accrual:{shipment_ref}:departure", "shipment_ref": shipment_ref,
              "accrued_on": on_board.isoformat(), "freight": _usd(freight)}
    if duty_row is not None:
        detail.update(duty=_usd(duty_row["duty_minor"]), mpf=_usd(duty_row["mpf_minor"]),
                      hmf=_usd(duty_row["hmf_minor"]))
    count = 0
    with db.transaction() as tx:
        for r in est_lines:
            tx.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation, quantity,
                                                           amount_minor, source)
                          VALUES (:s, 'accrued', 'freight', :c, :a, :q, :amt, :src)""",
                       {"s": s["id"], "c": r["code"], "a": r["allocation"], "q": Decimal(str(r["quantity"])),
                        "amt": r["amount_minor"], "src": r["source"]})
            count += 1
        if duty_row is not None:
            src = f"duty_estimate:{duty_row['id']}"
            for ln in _j(duty_row["detail"])["lines"]:
                duty = sum(Money.of(rt["duty"], USD).minor for rt in ln["rates"])
                if duty and ln.get("sku"):
                    tx.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation,
                                      amount_minor, sku, htsno, po_number, source)
                                  VALUES (:s, 'accrued', 'duty', 'duty', 'exact', :amt, :sku, :h, :po, :src)""",
                               {"s": s["id"], "amt": duty, "sku": ln["sku"], "h": ln["htsno"],
                                "po": ln.get("poNumber"), "src": src})
                    count += 1
            for code in ("mpf", "hmf"):
                if duty_row[f"{code}_minor"]:
                    tx.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation,
                                      amount_minor, source)
                                  VALUES (:s, 'accrued', 'fee', :c, 'value', :amt, :src)""",
                               {"s": s["id"], "c": code, "amt": duty_row[f"{code}_minor"], "src": src})
                    count += 1
        events = [_keep_event(tx, s, LOADED_ON_BOARD, loaded_on_board_detail(tx, s, on_board)),
                  _keep_event(tx, s, COSTS_ACCRUED, detail)]
    return Accrual(events, count, notes)


# ---- free time --------------------------------------------------------------------------------

def free_time_record(db: Executor, c: trk.Container, *, today: date | None = None) -> fb.FreeTimeRecord:
    out = tracking_service.close_out(db, c.id, today=today)
    reached = trk.track(db, c.id).reached()

    def day(m):
        r = reached.get(m)
        return tracking_service.local_day(r.at) if r and r.at else None

    return fb.FreeTimeRecord(c.number, out["demurrageDays"], Money(out["demurrageMinor"], USD), out["detentionDays"],
                             Money(out["detentionMinor"], USD), day(Milestone.FULL_OUT), day(Milestone.EMPTY_IN))


def accrue_free_time(db: Executor, container_number: str, *, shipment_ref: str) -> Accrual:
    """When the empty is back: demurrage and detention from the terminal's dates, kept as accrued
    cost lines once per container, so landed cost and margin know them before the invoice does.

    They are not sent to the books. The charge is only payable if the carrier or terminal invoices
    it within the FMC's 30 days, and a good share is disputed and waived; the books take it when
    the invoice arrives (a Freight Billed of its own, not final, all of it onto the goods)."""
    c = next((b for b in trk.containers(db, shipment_ref) if b.number == container_number), None)
    if c is None:
        raise NotFound(f"container {container_number} is not on {shipment_ref}")
    s = shipment(db, shipment_ref)
    src = f"free_time:{c.number}"
    if db.execute("SELECT 1 FROM logistics.cost_line WHERE source = :src", {"src": src}):
        return Accrual([], 0, ["already accrued"])
    rec = free_time_record(db, c)
    if rec.empty_in is None:
        raise Invalid(f"{c.number} is not back empty yet: free time is still running")
    owed = [(code, rec.days(code), rec.amount(code)) for code in fb.FREE_TIME if rec.amount(code).minor]
    if not owed:
        return Accrual([], 0, [f"{c.number} came back inside its free time"])
    with db.transaction() as tx:
        for code, days, amount in owed:
            tx.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation, quantity,
                                                           amount_minor, container_number, source)
                          VALUES (:s, 'accrued', 'freight', :c, :a, :q, :amt, :box, :src)""",
                       {"s": s["id"], "c": code, "a": BY_CODE[code].allocation, "q": days, "amt": amount.minor,
                        "box": c.number, "src": src})
    return Accrual([], len(owed), [f"{code} {days} days, {amount.as_decimal()}" for code, days, amount in owed])


# ---- the forwarder's bill ------------------------------------------------------------------------

def _shipment_for(db: Executor, bill: fb.ForwarderBill) -> dict | None:
    if bill.bl_number:
        rows = db.execute("SELECT * FROM logistics.shipment WHERE hbl_number = :b OR mbl_number = :b",
                          {"b": bill.bl_number})
        if rows:
            return rows[0]
    m = re.search(r"SHP-\d{4,}", bill.reference or "")
    if m:
        rows = db.execute("SELECT * FROM logistics.shipment WHERE shipment_ref = :r", {"r": m.group(0)})
        return rows[0] if rows else None
    return None


def _accrued_lines(db: Executor, shipment_id: int, bill_id: int | None = None) -> list[fb.Accrued]:
    """What is accrued now, and what this bill already replaced (a bill read again compares
    with what it replaced the first time)."""
    rows = db.execute("""SELECT code, quantity, amount_minor, container_number FROM logistics.cost_line
                         WHERE shipment_id = :s AND kind = 'freight'
                           AND (state = 'accrued' OR (state = 'replaced' AND replaced_by = :b)) ORDER BY id""",
                      {"s": shipment_id, "b": bill_id})
    out = []
    for r in rows:
        q = Decimal(str(r["quantity"]))
        amt = Money(int(r["amount_minor"]), USD)
        unit = Money(int(amt.minor / q), USD) if q else amt
        out.append(fb.Accrued(r["code"], q, unit, amt, r["container_number"]))
    return out


def _terms(db: Executor, shipment_id: int) -> list[str]:
    return [r["incoterm"] for r in db.execute("""
        SELECT po.incoterm FROM logistics.shipment_po sp JOIN purchasing.purchase_order po
        ON po.id = sp.purchase_order_id WHERE sp.shipment_id = :s""", {"s": shipment_id})]


def _raise(db: Executor, *, key: str, title: str, shipment_ref: str, document_id: int | None,
           amount: Money | None, evidence: dict) -> bool:
    rows = db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, shipment_ref,
                                   document_id, amount_minor, currency, evidence, raised_by)
        VALUES (:k, 'freight_vs_accrual', 'freight', 'open', 'ap_clerk', :t, :ref, :doc, :amt, :cur, :ev, 'freight')
        ON CONFLICT (exception_key) DO NOTHING RETURNING id""",
                      {"k": key, "t": title[:500], "ref": shipment_ref, "doc": document_id,
                       "amt": None if amount is None else amount.minor, "cur": None if amount is None else USD,
                       "ev": evidence})
    return bool(rows)


def vendor_code(db: Executor, vendor: str) -> str | None:
    """The forwarder's code for the books: a supplier of that name, else the vendor the books
    sync maps by that name (day 18). None: the payable has no vendor until a person maps it."""
    rows = db.execute("SELECT code FROM master.supplier WHERE lower(name) = lower(:n) ORDER BY code LIMIT 1",
                      {"n": vendor})
    if not rows:
        rows = db.execute("""SELECT supplier_code AS code FROM integration.qbo_vendor_map
                             WHERE lower(qbo_name) = lower(:n) ORDER BY supplier_code LIMIT 1""", {"n": vendor})
    return rows[0]["code"] if rows else None


def freight_billed_detail(bill: fb.ForwarderBill, shipment_ref: str, final: bool, code: str | None = None) -> dict:
    """Day 17's Freight Billed: what the forwarder is owed for freight (advanced duty is the 7501's)."""
    out = {"event_id": f"bill:{bill.bill_ref}", "shipment_ref": shipment_ref, "vendor": bill.vendor,
           "bill_ref": bill.bill_ref, "billed_on": bill.bill_date.isoformat(),
           "amount": str(bill.freight.as_decimal()), "final": final}
    if code:
        out["supplier_code"] = code
    return out


def save_forwarder_bill_extraction(db: Executor, document_id: int, ex: Extraction) -> dict:
    """The doc pipeline's saver for the forwarder invoice blueprint."""
    parsed = fb.from_extraction(ex)
    checks: list[Check] = list(parsed.checks)
    bill = parsed.bill
    s = _shipment_for(db, bill) if bill else None
    if bill and s is None:
        checks.append(Check("bill_shipment_not_found", "error",
                            f"no shipment has B/L {bill.bl_number!r} or reference {bill.reference!r}", "bl_number"))
    status = "needs_review" if (bill is None or any(c.severity == "error" for c in checks)) else "extracted"
    result = {"documentId": document_id, "status": status, "checks": [c.code for c in checks]}

    with db.transaction() as tx:
        tx.execute("DELETE FROM docs.extracted_field WHERE document_id = :d", {"d": document_id})
        tx.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": document_id})
        documents_repo.store_fields(tx, document_id, ex)
        documents_repo.store_checks(tx, document_id, checks)
        documents_repo.finish(tx, document_id, status, ex)
        if bill is None or s is None:
            return result
        other = tx.execute("SELECT document_id FROM logistics.freight_bill WHERE vendor = :v AND bill_ref = :r",
                           {"v": bill.vendor, "r": bill.bill_ref})
        if other and other[0]["document_id"] != document_id:
            tx.execute("UPDATE docs.document SET status = 'needs_review' WHERE id = :d", {"d": document_id})
            return {**result, "status": "needs_review", "checks": result["checks"] + ["duplicate_bill_ref"]}
        prior = tx.execute("SELECT id FROM logistics.freight_bill WHERE vendor = :v AND bill_ref = :r",
                           {"v": bill.vendor, "r": bill.bill_ref})
        boxes = trk.containers(tx, s["shipment_ref"])
        records = {c.number: free_time_record(tx, c, today=bill.bill_date) for c in boxes}
        final = fb.final_on(bill, [r.empty_in for r in records.values()])
        comparison = fb.compare(bill, _accrued_lines(tx, s["id"], prior[0]["id"] if prior else None), terms=_terms(tx, s["id"]), free_time=records,
                                final=final)
        row = tx.execute("""
            INSERT INTO logistics.freight_bill (vendor, bill_ref, shipment_id, document_id, bill_date, final, detail,
                                                freight_minor, advanced_minor, comparison)
            VALUES (:v, :r, :s, :d, :bd, :final, :detail, :fr, :adv, :cmp)
            ON CONFLICT (vendor, bill_ref) DO UPDATE SET detail = EXCLUDED.detail, comparison = EXCLUDED.comparison
            RETURNING id""",
            {"v": bill.vendor, "r": bill.bill_ref, "s": s["id"], "d": document_id, "bd": bill.bill_date,
             "final": final, "detail": bill.as_dict(), "fr": bill.freight.minor, "adv": bill.advanced.minor,
             "cmp": comparison.as_dict()})
        bill_id = row[0]["id"]
        if not tx.execute("SELECT 1 FROM logistics.cost_line WHERE source = :src", {"src": f"bill:{bill.bill_ref}"}):
            # a final bill settles the departure accrual; a bill settles the free time it charges, per box
            tx.execute("""UPDATE logistics.cost_line SET state = 'replaced', replaced_by = :b
                          WHERE shipment_id = :s AND state = 'accrued' AND kind = 'freight'
                            AND ((:final AND NOT code = ANY(CAST(:ft AS text[])))
                                 OR (code = ANY(CAST(:billed AS text[]))
                                     AND (container_number IS NULL OR container_number = ANY(CAST(:boxes AS text[])))))""",
                       {"b": bill_id, "s": s["id"], "final": final, "ft": _pg_array(fb.FREE_TIME),
                        "billed": _pg_array({ln.code for ln in bill.lines}),
                        "boxes": _pg_array({ln.container for ln in bill.lines if ln.container})})
            for ln in bill.lines:
                if ln.code in fb.NOT_FREIGHT:
                    continue
                tx.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation, quantity,
                                                               amount_minor, container_number, source)
                              VALUES (:s, 'actual', 'freight', :c, :a, :q, :amt, :box, :src)""",
                           {"s": s["id"], "c": ln.code, "a": BY_CODE[ln.code].allocation, "q": ln.quantity,
                            "amt": ln.amount.minor, "box": ln.container, "src": f"bill:{bill.bill_ref}"})
        code = vendor_code(tx, bill.vendor)
        raised = []
        for d in comparison.differences:
            key = d.key(bill.bill_ref)
            if _raise(tx, key=key, title=f"{bill.vendor} bill {bill.bill_ref} ({s['shipment_ref']}): {d.message}",
                      shipment_ref=s["shipment_ref"], document_id=document_id, amount=d.amount,
                      evidence={**d.as_dict(), "billRef": bill.bill_ref, "final": final}):
                raised.append(key)
    out = {**result, "billRef": bill.bill_ref, "shipmentRef": s["shipment_ref"], "final": final,
           "variance": str(comparison.variance.as_decimal()), "differences": len(comparison.differences),
           "vendorCode": code, "exceptionsRaised": raised}
    if status == "extracted":
        out["events"] = [{"Source": EVENT_SOURCE, "DetailType": FREIGHT_BILLED,
                          "Detail": freight_billed_detail(bill, s["shipment_ref"], final, code)}]
    return out


# ---- reading -----------------------------------------------------------------------------------

def costs_view(db: Executor, shipment_ref: str) -> dict:
    s = shipment(db, shipment_ref)
    lines = db.execute("""SELECT state, kind, code, allocation, quantity, amount_minor, container_number, sku, htsno,
                                 po_number, source FROM logistics.cost_line WHERE shipment_id = :s
                          ORDER BY id""", {"s": s["id"]})
    bills = db.execute("""SELECT vendor, bill_ref, bill_date, final, freight_minor, advanced_minor, comparison
                          FROM logistics.freight_bill WHERE shipment_id = :s ORDER BY bill_date, id""", {"s": s["id"]})
    accruals = db.execute("""SELECT event_id, detail_type, detail FROM logistics.cost_accrual WHERE shipment_id = :s
                             ORDER BY id""", {"s": s["id"]})

    def total(states, kind=None):
        return _usd(sum(int(r["amount_minor"]) for r in lines
                        if r["state"] in states and (kind is None or r["kind"] == kind)))

    return {"shipmentRef": shipment_ref,
            "current": {"freight": total(("accrued", "actual"), "freight"), "duty": total(("accrued",), "duty"),
                        "fees": total(("accrued",), "fee")},
            "estimate": total(("estimate",), "freight"),
            "lines": [{"state": r["state"], "kind": r["kind"], "code": r["code"], "allocation": r["allocation"],
                       "quantity": str(Decimal(str(r["quantity"])).normalize()), "amount": _usd(r["amount_minor"]),
                       "container": r["container_number"], "sku": r["sku"], "htsno": r["htsno"],
                       "poNumber": r["po_number"], "source": r["source"]} for r in lines],
            "accruals": [{"eventId": a["event_id"], "type": a["detail_type"], "detail": _j(a["detail"])}
                         for a in accruals],
            "bills": [{"vendor": b["vendor"], "billRef": b["bill_ref"], "billDate": str(b["bill_date"]),
                       "final": b["final"], "freight": _usd(b["freight_minor"]), "advanced": _usd(b["advanced_minor"]),
                       "comparison": _j(b["comparison"])} for b in bills]}
