"""Classification, rates, duty estimates and entry summaries (day 8).

The estimate is built from what is on the shipment: the PO lines of every PO on it, each
supplier item mapped to our SKU (day 4), each SKU classified to a 10-digit HTS number by a
person. A line we can't classify, map or price is a problem on the estimate, never a guess.

The broker's 7501 arrives as a document (BDA, the day 2 pipeline). It is checked on its own,
stored once per entry number, compared with the latest estimate, and every difference raises an
exception for the controller. Booking the 7501 ("Entry Summary Filed") is not resolving the
difference: the books record what is owed; the controller decides whether the entry is right
(a post-summary correction, a protest, a classification change for next time).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from db import delay_repo, documents_repo, fx_repo
from db.executor import Executor
from db.tracking_repo import NotFound, shipment
from integrations.usitc.client import Line
from truemargin.bda import Extraction
from truemargin.duty import compare as cmp
from truemargin.duty import entry_summary as es
from truemargin.duty.estimate import DutyEstimate, EntryLine, Problem, estimate
from truemargin.duty.rates import HTS10, HtsRate, RateBook, TariffAction
from truemargin.invoices import Check
from truemargin.money import Money

EVENT_SOURCE = "truemargin"
ENTRY_SUMMARY_FILED = "Entry Summary Filed"
DEFAULT_TRANSIT_DAYS = 35            # no ETA yet: departure plus a typical Yantian to Newark crossing
ARN = re.compile(r"^arn:aws:(iam|sts)::\d{12}:")


class Invalid(ValueError):
    pass


# ---- classification and rates ---------------------------------------------------------------

def classify(db: Executor, sku: str, htsno: str, *, by: str, basis: str) -> None:
    """A person classifies a SKU. Kept with who and why; the SKU carries the current number."""
    if not HTS10.match(htsno or ""):
        raise Invalid(f"{htsno!r} is not a 10-digit HTS number (dddd.dd.dddd)")
    if not ARN.match(by or ""):
        raise Invalid("a classification needs the signed caller's ARN")
    if not (basis or "").strip():
        raise Invalid("say what the classification rests on (a ruling, the broker's advice, the GRI)")
    with db.transaction() as tx:
        rows = tx.execute("UPDATE master.sku SET hts_code = :h WHERE sku = :s RETURNING id", {"h": htsno, "s": sku})
        if not rows:
            raise NotFound(f"SKU {sku} not found")
        tx.execute("""INSERT INTO master.sku_classification (sku_id, htsno, classified_by, basis)
                      VALUES (:id, :h, :by, :basis)""", {"id": rows[0]["id"], "h": htsno, "by": by, "basis": basis})


@dataclass(frozen=True)
class RatesStored:
    added: list[str]
    unchanged: list[str]
    changed: list[str]


def store_lines(db: Executor, lines: list[Line], *, effective_from: date, retrieved_on: date) -> RatesStored:
    """Keep the schedule's rates by date. A number whose rate changed closes the old row the day
    before and opens a new one; an unchanged rate is left alone (its first retrieval stands)."""
    added, unchanged, changed = [], [], []
    with db.transaction() as tx:
        for ln in lines:
            open_rows = tx.execute("""SELECT id, general, effective_from FROM master.hts_rate
                                      WHERE htsno = :h AND effective_to IS NULL""", {"h": ln.htsno})
            if open_rows and open_rows[0]["general"] == ln.general:
                unchanged.append(ln.htsno)
                continue
            if open_rows:
                if date.fromisoformat(str(open_rows[0]["effective_from"])) >= effective_from:
                    raise Invalid(f"{ln.htsno}: a rate from {open_rows[0]['effective_from']} is already stored")
                tx.execute("UPDATE master.hts_rate SET effective_to = :to WHERE id = :id",
                           {"to": effective_from - timedelta(days=1), "id": open_rows[0]["id"]})
                changed.append(ln.htsno)
            else:
                added.append(ln.htsno)
            tx.execute("""INSERT INTO master.hts_rate (htsno, general, rate_from, description, chapter99,
                                                       effective_from, retrieved_on)
                          VALUES (:h, :g, :rf, :d, :c99, :ef, :ret)""",
                       {"h": ln.htsno, "g": ln.general, "rf": ln.rate_from, "d": ln.description[:500],
                        "c99": list(ln.chapter99), "ef": effective_from, "ret": retrieved_on})
    return RatesStored(added, unchanged, changed)


def store_action(db: Executor, a: TariffAction, *, source: str) -> None:
    db.execute("""INSERT INTO master.tariff_action (heading, name, rate, countries, covers, excludes,
                                                     effective_from, effective_to, source)
                  VALUES (:h, :n, :r, :c, :cov, :ex, :ef, :et, :src)
                  ON CONFLICT (heading, effective_from) DO UPDATE SET effective_to = EXCLUDED.effective_to,
                      rate = EXCLUDED.rate, covers = EXCLUDED.covers, excludes = EXCLUDED.excludes""",
               {"h": a.heading, "n": a.name, "r": a.rate, "c": list(a.countries), "cov": list(a.covers),
                "ex": list(a.excludes), "ef": a.effective_from, "et": a.effective_to, "src": source})


def _j(v):
    """jsonb comes back parsed from psycopg and as text from the Data API."""
    return json.loads(v) if isinstance(v, str) else v


def _d(v) -> date | None:
    return None if v is None else date.fromisoformat(str(v)[:10])


def rate_book(db: Executor) -> RateBook:
    rates = [HtsRate(r["htsno"], r["general"], _d(r["effective_from"]), _d(r["effective_to"]),
                     r["description"].rsplit(": ", 1)[-1], r["source"])
             for r in db.execute("SELECT * FROM master.hts_rate ORDER BY htsno, effective_from")]
    actions = [TariffAction(r["heading"], r["name"], r["rate"], tuple(_j(r["countries"])), tuple(_j(r["covers"])),
                            _d(r["effective_from"]), _d(r["effective_to"]), tuple(_j(r["excludes"]) or ()))
               for r in db.execute("SELECT * FROM master.tariff_action ORDER BY heading, effective_from")]
    return RateBook(rates, actions)


# ---- the estimate ---------------------------------------------------------------------------

def entry_lines(db: Executor, shipment_ref: str) -> tuple[list[EntryLine], list[Problem]]:
    s = shipment(db, shipment_ref)
    rows = db.execute("""
        SELECT po.po_number, po.currency, sup.country, l.line_no, l.description, l.line_total_minor,
               i.code AS item_code, k.sku, k.hts_code
        FROM logistics.shipment_po sp
        JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
        JOIN master.supplier sup ON sup.id = po.supplier_id
        JOIN purchasing.po_line l ON l.po_id = po.id
        JOIN master.supplier_item i ON i.id = l.supplier_item_id
        LEFT JOIN master.sku_mapping m ON m.supplier_item_id = i.id AND m.retired_at IS NULL
        LEFT JOIN master.sku k ON k.id = m.sku_id
        WHERE sp.shipment_id = :s ORDER BY po.po_number, l.line_no""", {"s": s["id"]})
    lines, problems = [], []
    for n, r in enumerate(rows, start=1):
        label = f"{r['po_number']} line {r['line_no']} ({r['item_code']})"
        if r["sku"] is None:
            problems.append(Problem(n, "not_mapped", f"{label} is not mapped to a SKU"))
            continue
        if not r["hts_code"]:
            problems.append(Problem(n, "not_classified", f"{r['sku']} has no HTS number: a person classifies it"))
            continue
        lines.append(EntryLine(n, r["hts_code"], r["description"], r["country"],
                               Money(int(r["line_total_minor"]), r["currency"]), r["sku"], r["po_number"]))
    return lines, problems + _invoice_hs_checks(db, s["id"])


def _invoice_hs_checks(db: Executor, shipment_id: int) -> list[Problem]:
    """The factory's 6-digit HS code on the invoice against our classification. A difference
    is not the factory's call to make, but it is worth a look (and the broker will see it too)."""
    rows = db.execute("""
        SELECT ci.invoice_number, cl.line_no, cl.item_code, cl.hs_code, k.sku, k.hts_code
        FROM logistics.shipment_po sp
        JOIN docs.commercial_invoice ci ON ci.purchase_order_id = sp.purchase_order_id
        JOIN docs.commercial_invoice_line cl ON cl.document_id = ci.document_id
        JOIN master.supplier_item i ON i.code = cl.item_code AND i.supplier_id = ci.supplier_id
        LEFT JOIN master.sku_mapping m ON m.supplier_item_id = i.id AND m.retired_at IS NULL
        LEFT JOIN master.sku k ON k.id = m.sku_id
        WHERE sp.shipment_id = :s ORDER BY ci.invoice_number, cl.line_no""", {"s": shipment_id})
    out = []
    for r in rows:
        theirs = re.sub(r"\D", "", r["hs_code"] or "")[:6]
        ours = re.sub(r"\D", "", r["hts_code"] or "")[:6]
        if theirs and ours and theirs != ours:
            out.append(Problem(None, "invoice_hs_differs",
                               f"invoice {r['invoice_number']} line {r['line_no']} says HS {r['hs_code']} for "
                               f"{r['sku']}, which we classify as {r['hts_code']}"))
    return out


def expected_entry_date(db: Executor, shipment_ref: str) -> tuple[date, str]:
    etas = delay_repo.eta_history(db, shipment_ref)
    if etas:
        return etas[-1], "eta"
    s = shipment(db, shipment_ref)
    if s["etd"] is None:
        raise Invalid(f"{shipment_ref} has no ETA and no ETD to estimate an entry date from")
    return _d(s["etd"]) + timedelta(days=DEFAULT_TRANSIT_DAYS), "etd_plus_transit"


@dataclass(frozen=True)
class Saved:
    id: int
    version: int
    estimate: DutyEstimate


def estimate_shipment(db: Executor, shipment_ref: str, *, estimated_on: date,
                      entry_date: date | None = None, reason: str = "requested") -> Saved | None:
    """Price the shipment's lines for its entry date and keep it as a new version. A departure
    estimate is made once per shipment (None when it already exists)."""
    s = shipment(db, shipment_ref)
    basis = "given"
    if entry_date is None:
        entry_date, basis = expected_entry_date(db, shipment_ref)
    lines, problems = entry_lines(db, shipment_ref)
    fx: dict[str, Decimal] = {}
    for cur in sorted({ln.value.currency for ln in lines} - {"USD"}):
        r = fx_repo.rate_on(db, cur, estimated_on)
        if r is not None:
            fx[cur] = r.rate
    est = estimate(lines, book=rate_book(db), entry_date=entry_date, fx=fx, since=estimated_on)
    est.problems[:0] = problems
    detail = {**est.as_dict(), "entryDateBasis": basis, "fxSource": "ECB reference rate on the estimate day; "
              "the broker converts at CBP's certified rate for the export date"}
    with db.transaction() as tx:
        if reason == "departure" and tx.execute(
                """SELECT 1 FROM logistics.duty_estimate WHERE shipment_id = :s AND reason = 'departure'""",
                {"s": s["id"]}):
            return None
        version = tx.execute("""SELECT coalesce(max(version), 0) + 1 AS v FROM logistics.duty_estimate
                                WHERE shipment_id = :s""", {"s": s["id"]})[0]["v"]
        row = tx.execute("""
            INSERT INTO logistics.duty_estimate (shipment_id, version, reason, estimated_on, entry_date, detail,
                                                 entered_minor, duty_minor, mpf_minor, hmf_minor, complete)
            VALUES (:s, :v, :reason, :on, :ed, :detail, :ev, :duty, :mpf, :hmf, :complete) RETURNING id""",
            {"s": s["id"], "v": version, "reason": reason, "on": estimated_on, "ed": entry_date, "detail": detail,
             "ev": est.entered_value.minor, "duty": est.duty.minor, "mpf": est.mpf.minor, "hmf": est.hmf.minor,
             "complete": est.complete})
    return Saved(row[0]["id"], version, est)


def latest_estimate(db: Executor, shipment_ref: str) -> dict | None:
    s = shipment(db, shipment_ref)
    rows = db.execute("""SELECT * FROM logistics.duty_estimate WHERE shipment_id = :s
                         ORDER BY version DESC LIMIT 1""", {"s": s["id"]})
    return rows[0] if rows else None


def _estimate_from_row(db: Executor, row: dict) -> DutyEstimate:
    """Rebuild the stored estimate (the lines as they were priced then, not as they'd price now)."""
    from truemargin.duty.estimate import LineDuty
    from truemargin.duty.rates import Applied
    d = _j(row["detail"])
    lines = [LineDuty(ln["lineNo"], ln["htsno"], ln["description"], Money.of(ln["enteredValue"], "USD"),
                      tuple((Applied(r["number"], r["label"], r["rate"], Decimal(0)), Money.of(r["duty"], "USD"))
                            for r in ln["rates"]), ln.get("sku"), ln.get("poNumber"))
             for ln in d["lines"]]
    return DutyEstimate(entry_date=_d(row["entry_date"]), lines=lines)


# ---- the entry summary ----------------------------------------------------------------------

def _shipment_for(db: Executor, summary: es.EntrySummary) -> dict | None:
    if summary.bl_number:
        rows = db.execute("""SELECT * FROM logistics.shipment WHERE mbl_number = :b OR hbl_number = :b""",
                          {"b": summary.bl_number})
        if rows:
            return rows[0]
    m = re.search(r"SHP-\d{4,}", summary.reference or "")
    if m:
        rows = db.execute("SELECT * FROM logistics.shipment WHERE shipment_ref = :r", {"r": m.group(0)})
        return rows[0] if rows else None
    return None


def _raise(db: Executor, *, key: str, title: str, shipment_ref: str, document_id: int | None,
           amount: Money | None, evidence: dict) -> bool:
    rows = db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, shipment_ref,
                                   document_id, amount_minor, currency, evidence, raised_by)
        VALUES (:k, 'duty_vs_estimate', 'duty', 'open', 'controller', :t, :ref, :doc, :amt, :cur, :ev, 'duty')
        ON CONFLICT (exception_key) DO NOTHING RETURNING id""",
                      {"k": key, "t": title[:500], "ref": shipment_ref, "doc": document_id,
                       "amt": None if amount is None else amount.minor, "cur": None if amount is None else "USD",
                       "ev": evidence})
    return bool(rows)


def broker_code(db: Executor, entry_number: str) -> str | None:
    """The broker's supplier code for the books. An entry number starts with the filer code CBP gave
    the broker (KCB-2611274 is Keystone's), so the payable lands under the code the bill is later
    paid against (day 26). None when no supplier or QuickBooks vendor carries that code."""
    filer = (entry_number or "")[:3].upper()
    if len(filer) != 3:
        return None
    rows = db.execute("""SELECT code FROM master.supplier WHERE code = :f
                         UNION SELECT supplier_code FROM integration.qbo_vendor_map WHERE supplier_code = :f""",
                      {"f": filer})
    return rows[0]["code"] if rows else None


def event_detail(summary: es.EntrySummary, shipment_ref: str, code: str | None = None) -> dict:
    """What day 17's posting rule reads: duty, MPF and HMF owed to the broker for this entry."""
    out = {"event_id": f"7501:{summary.entry_number}", "shipment_ref": shipment_ref,
           "entry_number": summary.entry_number,
           "filed_on": (summary.summary_date or summary.entry_date).isoformat(),
           "duty": str(summary.duty.as_decimal()), "mpf": str(summary.mpf.as_decimal()),
           "hmf": str(summary.hmf.as_decimal())}
    if code:
        out["supplier_code"] = code
    return out


def save_entry_summary_extraction(db: Executor, document_id: int, ex: Extraction) -> dict:
    """The doc pipeline's saver for the 7501 blueprint. Returns the workflow summary, with the
    event to publish when the form is clean and its shipment is known."""
    parsed = es.from_extraction(ex)
    checks: list[Check] = list(parsed.checks)
    summary = parsed.summary
    s = _shipment_for(db, summary) if summary else None
    if summary and s is None:
        checks.append(Check("shipment_not_found", "error",
                            f"no shipment has B/L {summary.bl_number!r} or reference {summary.reference!r}",
                            "bl_number"))
    status = "needs_review" if (summary is None or any(c.severity == "error" for c in checks)) else "extracted"
    result = {"documentId": document_id, "status": status, "checks": [c.code for c in checks]}

    with db.transaction() as tx:
        tx.execute("DELETE FROM docs.extracted_field WHERE document_id = :d", {"d": document_id})
        tx.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": document_id})
        documents_repo.store_fields(tx, document_id, ex)
        documents_repo.store_checks(tx, document_id, checks)
        documents_repo.finish(tx, document_id, status, ex)
        if summary is None or s is None:
            return result
        other = tx.execute("SELECT document_id FROM logistics.entry_summary WHERE entry_number = :e",
                           {"e": summary.entry_number})
        if other and other[0]["document_id"] != document_id:
            tx.execute("UPDATE docs.document SET status = 'needs_review' WHERE id = :d", {"d": document_id})
            return {**result, "status": "needs_review", "checks": result["checks"] + ["duplicate_entry_number"]}
        est_row = latest_estimate(tx, s["shipment_ref"])
        comparison = cmp.compare(_estimate_from_row(tx, est_row), summary) if est_row else None
        tx.execute("""
            INSERT INTO logistics.entry_summary (entry_number, shipment_id, document_id, entry_date, summary_date,
                                                 detail, entered_minor, duty_minor, mpf_minor, hmf_minor,
                                                 estimate_id, comparison)
            VALUES (:e, :s, :d, :ed, :sd, :detail, :ev, :duty, :mpf, :hmf, :est, :cmp)
            ON CONFLICT (entry_number) DO UPDATE SET detail = EXCLUDED.detail, estimate_id = EXCLUDED.estimate_id,
                comparison = EXCLUDED.comparison""",
            {"e": summary.entry_number, "s": s["id"], "d": document_id, "ed": summary.entry_date,
             "sd": summary.summary_date, "detail": summary.as_dict(), "ev": summary.entered_value.minor,
             "duty": summary.duty.minor, "mpf": summary.mpf.minor, "hmf": summary.hmf.minor,
             "est": est_row["id"] if est_row else None, "cmp": comparison.as_dict() if comparison else None})
        raised = []
        if comparison is None:
            key = f"duty:{summary.entry_number}:entry:no_estimate"
            if _raise(tx, key=key, title=f"Entry {summary.entry_number} for {s['shipment_ref']} has no duty estimate "
                      "to compare with", shipment_ref=s["shipment_ref"], document_id=document_id,
                      amount=summary.duty + summary.mpf + summary.hmf, evidence={"entry": summary.as_dict()}):
                raised.append(key)
        else:
            for d in comparison.differences:
                key = d.key(summary.entry_number)
                if _raise(tx, key=key, title=f"Entry {summary.entry_number} ({s['shipment_ref']}): {d.message}",
                          shipment_ref=s["shipment_ref"], document_id=document_id, amount=d.amount,
                          evidence={**d.as_dict(), "estimateId": est_row["id"], "estimateVersion": est_row["version"]}):
                    raised.append(key)
    out = {**result, "entryNumber": summary.entry_number, "shipmentRef": s["shipment_ref"],
           "differences": len(comparison.differences) if comparison else None, "exceptionsRaised": raised}
    if status == "extracted":
        out["events"] = [{"Source": EVENT_SOURCE, "DetailType": ENTRY_SUMMARY_FILED,
                          "Detail": event_detail(summary, s["shipment_ref"], broker_code(db, summary.entry_number))}]
    return out


def duty_view(db: Executor, shipment_ref: str) -> dict:
    s = shipment(db, shipment_ref)
    est = latest_estimate(db, shipment_ref)
    entries = db.execute("""SELECT entry_number, entry_date, detail, comparison FROM logistics.entry_summary
                            WHERE shipment_id = :s ORDER BY entry_date, entry_number""", {"s": s["id"]})
    return {"shipmentRef": shipment_ref,
            "estimate": None if est is None else {"version": est["version"], "reason": est["reason"],
                                                  "estimatedOn": str(est["estimated_on"]),
                                                  **_j(est["detail"])},
            "entries": [{"entryNumber": e["entry_number"], "entryDate": str(e["entry_date"]),
                         "summary": _j(e["detail"]), "comparison": _j(e["comparison"])} for e in entries]}
