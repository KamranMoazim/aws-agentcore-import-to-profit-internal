"""Day 24: approvals. The packet a person decides from, and what their decision writes.

The workflow (truemargin_stack/approvals.py) calls `request` with its task token each time it waits
for a person. The approval API calls `packet` to show what there is to judge and `decide` to record
the decision. `decide` writes everything in one transaction (the decision record, the approval row and
the exception's own transition) and returns the task token; the caller sends it back afterwards. So
the database knows the decision even if Step Functions never hears it, and a retry only resends.

The packet's facts (numbers, proposal, evidence, diff, policy reason, what approving does) are hashed.
The person's decision names that hash, and `decide` rebuilds the facts and refuses a decision taken on
a packet that has since changed: an approval binds to what the person was shown.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable

from db import exceptions_repo, triage_repo
from db.executor import Executor
from truemargin.approvals import rights
from truemargin.exceptions import lifecycle, taxonomy
from truemargin.triage import decision_record, decision_rights, tools

APPROVALS = lifecycle.Actor(rights.SYSTEM_ACTOR, "system")
PROPOSER = triage_repo.AGENT.id
SIMILAR_DAYS = 365
DECIDED_KINDS = ("approval", "edited_approval", "rejection", "auto_resolution")
LINE_FIELDS = ("item_code", "quantity", "cartons", "units_per_carton", "unit_price", "amount")   # what a line ref shows


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _approval(r: dict | None) -> dict | None:
    if r is None:
        return None
    out = dict(r)
    if isinstance(out.get("decided_roles"), str):
        out["decided_roles"] = [x for x in out["decided_roles"].strip("{}").split(",") if x]
    return out


def latest_approval(db: Executor, exception_id: int, lock: bool = False) -> dict | None:
    rows = db.execute("SELECT * FROM ops.approval WHERE exception_id = :e ORDER BY id DESC LIMIT 1"
                      + (" FOR UPDATE" if lock else ""), {"e": exception_id})
    return _approval(rows[0]) if rows else None


def approvals(db: Executor, exception_id: int) -> list[dict]:
    return [_approval(r) for r in db.execute("SELECT * FROM ops.approval WHERE exception_id = :e ORDER BY id",
                                            {"e": exception_id})]


def _record(db: Executor, record_id: int) -> dict:
    rows = db.execute("SELECT * FROM ops.decision_record WHERE id = :i", {"i": record_id})
    if not rows:
        raise exceptions_repo.NotFound(f"decision record {record_id} not found")
    r = dict(rows[0])
    r["body"] = exceptions_repo._json(r["body"])
    if isinstance(r.get("evidence"), str):
        r["evidence"] = [x.strip('"') for x in r["evidence"].strip("{}").split(",") if x]
    return r


def latest_proposal(db: Executor, exception_id: int) -> dict | None:
    rs = [r for r in triage_repo.records(db, exception_id) if r["kind"] == "proposal"]
    return rs[-1] if rs else None


# ---- money at risk ------------------------------------------------------------------------------

def at_risk(db: Executor, row: dict) -> tuple[int | None, bool]:
    """(US cents at risk, whether there is money at risk with no dollar figure)."""
    vs = db.execute("SELECT amount_usd_minor FROM matching.variance WHERE exception_id = :e", {"e": row["id"]})
    if vs:
        if any(v["amount_usd_minor"] is None for v in vs):
            return None, True
        return sum(int(v["amount_usd_minor"]) for v in vs), False
    if row.get("amount_minor") is None:
        return None, False
    if (row.get("currency") or "").upper() == "USD":
        return int(row["amount_minor"]), False
    return None, True


def approved_usd(details: dict, row: dict, risk_usd: int | None) -> int | None:
    """The approved amount in US cents, when it can be told without a rate."""
    amount = details.get("amount_minor")
    if not isinstance(amount, int):
        return None
    cur = (details.get("currency") or row.get("currency") or "").upper()
    if cur == "USD":
        return amount
    base = row.get("amount_minor")
    if risk_usd is not None and base:
        return -(-amount * risk_usd // int(base))      # same rate as the exception's own figure, rounded up
    return None


# ---- the workflow's side ----------------------------------------------------------------------------

def output(a: dict, record: dict | None = None) -> dict:
    """What the workflow is told when a person has decided."""
    decision = {v: k for k, v in rights.STATUS.items()}[a["status"]]
    out = {"decision": decision, "approvalId": a["id"], "decisionRecordId": a["decision_record_id"],
           "decidedBy": a["decided_by"]}
    if record is not None:
        body = record["body"]
        if decision == "escalate":
            out.update(requiredRole="controller", requestedBy=a["decided_by"])
        elif decision in ("approve", "edit"):
            final = body["approved"] if decision == "edit" else body
            out.update(resolution=final["resolution"], details=final["details"])
    return out


def request(db: Executor, *, exception_id: int, proposal_record_id: int, task_token: str, execution_name: str,
            requested_by: str = PROPOSER, required_role: str | None = None, escalated_from: int | None = None,
            now: datetime | None = None) -> dict:
    """Store the workflow's token for a person's decision. Returns one of:

    {"waiting": True, ...}            a person decides; the token is stored
    {"decided": <output>}             already decided and the workflow never heard: send it now
    {"closed": "<why>"}               nothing to approve any more (a person resolved it directly)
    """
    now = now or _now()
    with db.transaction() as tx:
        rows = tx.execute("SELECT * FROM ops.exception WHERE id = :i FOR UPDATE", {"i": exception_id})
        if not rows:
            raise exceptions_repo.NotFound(f"exception {exception_id} not found")
        row = exceptions_repo._row(rows[0])
        last = latest_approval(tx, exception_id, lock=True)
        if last and last["status"] == "pending":
            if last["proposal_record_id"] != proposal_record_id:
                return {"closed": f"approval {last['id']} already waits on another proposal"}
            tx.execute("UPDATE ops.approval SET task_token = :t WHERE id = :i", {"t": task_token, "i": last["id"]})
            return {"waiting": True, "approvalId": last["id"], "requiredRole": last["required_role"]}
        if last and last["execution_name"] == execution_name and last["resumed_at"] is None \
                and last["id"] != escalated_from:
            return {"decided": output(last, _record(tx, last["decision_record_id"]))}
        if escalated_from is not None and last and last["id"] == escalated_from and last["resumed_at"] is None:
            tx.execute("UPDATE ops.approval SET resumed_at = :n WHERE id = :i", {"n": now, "i": last["id"]})
        if row["status"] not in ("proposed", "awaiting_approval"):
            return {"closed": f"the exception is {row['status']}; there is nothing to approve"}
        proposal = _record(tx, proposal_record_id)
        if proposal["kind"] != "proposal" or proposal["exception_id"] != exception_id:
            raise ValueError(f"decision record {proposal_record_id} is not a proposal on exception {exception_id}")
        if required_role:
            route = rights.Route(required_role, f"escalated by {requested_by}")
        else:
            route = rights.required_role(row["type"], *at_risk(tx, row))
        [new] = tx.execute("""
            INSERT INTO ops.approval (exception_id, proposal_record_id, required_role, requested_by, reason,
                execution_name, task_token, created_at)
            VALUES (:e, :p, :r, :by, :why, :x, :t, :now) RETURNING id""",
            {"e": exception_id, "p": proposal_record_id, "r": route.role, "by": requested_by, "why": route.reason,
             "x": execution_name, "t": task_token, "now": now})
        note = f"Waiting on the {route.role.replace('_', ' ')}: {route.reason}."
        details = {"approvalId": new["id"], "requiredRole": route.role, "proposalRecordId": proposal_record_id}
        if row["status"] == "proposed":
            exceptions_repo.act(tx, exception_id, lifecycle.Event("send_for_approval", note=note, details=details),
                                APPROVALS, now)
        else:
            exceptions_repo.act(tx, exception_id, lifecycle.Event("comment", note=note, details=details),
                                APPROVALS, now)
        return {"waiting": True, "approvalId": new["id"], "requiredRole": route.role}


def mark_resumed(db: Executor, approval_id: int, now: datetime | None = None) -> None:
    db.execute("UPDATE ops.approval SET resumed_at = :n WHERE id = :i AND resumed_at IS NULL",
               {"n": now or _now(), "i": approval_id})


# ---- the packet ---------------------------------------------------------------------------------

def _money(minor, cur) -> str:
    return f"{int(minor) / 100:,.2f} {cur or ''}".strip() if minor is not None else "no amount"


def describe_ref(db: Executor, ref: str) -> dict:
    """What one cited ref says, in a line a person can check. Missing records say so."""
    try:
        kind, key = tools.parse_ref(ref)
        found = triage_repo.ref_exists(db, ref)
    except ValueError:
        return {"ref": ref, "label": "not a ref the read tools return", "missing": True}
    if not found:
        return {"ref": ref, "label": "no such record", "missing": True}
    label = f"{kind.replace('_', ' ')} {key}"
    if kind == "variance":
        [v] = db.execute("""SELECT kind, quantity, amount_minor, currency, amount_usd_minor, percent_bp, reason
                            FROM matching.variance WHERE id = :i""", {"i": int(key)})
        qty = f"{v['quantity']} units, " if v["quantity"] is not None else ""
        pct = f", {v['percent_bp'] / 100:.2f}%" if v["percent_bp"] is not None else ""
        label = f"{v['kind'].replace('_', ' ')}: {qty}{_money(v['amount_minor'], v['currency'])}{pct}. {v['reason']}"
    elif kind == "match":
        [m] = db.execute("""SELECT po_number, line_no, sku, ordered, received, invoiced, status
                            FROM matching.match_result WHERE id = :i""", {"i": int(key)})
        label = (f"{m['po_number']} line {m['line_no']} {m['sku']}: ordered {m['ordered']}, "
                 f"received {m['received'] if m['received'] is not None else 'not yet'}, invoiced {m['invoiced']} "
                 f"({m['status'].replace('_', ' ')})")
    elif kind == "po_line":
        po, n = key.split("/", 1)
        [p] = db.execute("""SELECT l.description, l.quantity, l.uom, l.unit_price_minor, o.currency
                            FROM purchasing.po_line l JOIN purchasing.purchase_order o ON o.id = l.po_id
                            WHERE o.po_number = :po AND l.line_no = :n""", {"po": po, "n": int(n)})
        label = f"{po} line {n}: {p['quantity']} {p['uom']} {p['description']} at {_money(p['unit_price_minor'], p['currency'])}"
    elif kind == "packing_line":
        doc, n = key.split("/", 1)
        [p] = db.execute("""SELECT item_code, cartons, units_per_carton, packed_quantity FROM docs.packing_list_line
                            WHERE document_id = :d AND line_no = :n""", {"d": int(doc), "n": int(n)})
        label = (f"packing list (document {doc}) line {n} {p['item_code']}: {p['cartons']} cartons of "
                 f"{p['units_per_carton']}, {p['packed_quantity']} packed")
    elif kind == "invoice_line":
        doc, n = key.split("/", 1)
        [p] = db.execute("""SELECT l.item_code, l.quantity, l.unit_price_minor, l.amount_minor, i.currency
                            FROM docs.commercial_invoice_line l JOIN docs.commercial_invoice i
                            ON i.document_id = l.document_id WHERE l.document_id = :d AND l.line_no = :n""",
                         {"d": int(doc), "n": int(n)})
        label = (f"invoice (document {doc}) line {n} {p['item_code']}: {p['quantity']} at "
                 f"{_money(p['unit_price_minor'], p['currency'])} = {_money(p['amount_minor'], p['currency'])}")
    elif kind == "document":
        [d] = db.execute("SELECT file_name, doc_class FROM docs.document WHERE id = :i", {"i": int(key)})
        label = f"{d['doc_class'] or 'document'} {d['file_name']}"
    elif kind == "field":
        doc, path = key.split("/", 1)
        [f] = db.execute("SELECT value, confidence FROM docs.extracted_field WHERE document_id = :d AND path = :p",
                         {"d": int(doc), "p": path})
        conf = f" (read with {float(f['confidence']):.0%} confidence)" if f["confidence"] is not None else ""
        label = f"document {doc} {path} = {f['value']}{conf}"
    elif kind == "exception":
        [e] = db.execute("SELECT title, status FROM ops.exception WHERE id = :i", {"i": int(key)})
        label = f"exception {key}: {e['title']} ({e['status']})"
    return {"ref": ref, "label": label, "missing": False}


def diff(db: Executor, row: dict) -> dict:
    """The numbers side by side: what was ordered, billed and received, or accrued and billed."""
    if row["type"].startswith("match."):
        out = {"columns": ["", "PO", "Invoice", "Received", "Payable"], "rows": []}
        for m in db.execute("""
                SELECT DISTINCT r.id, r.po_number, r.line_no, r.sku, r.currency, r.ordered, r.received, r.invoiced,
                       r.payable_quantity, r.invoiced_minor, r.payable_minor, l.unit_price_minor AS po_price
                FROM matching.variance v JOIN matching.match_result r ON r.id = v.result_id
                LEFT JOIN purchasing.purchase_order o ON o.po_number = r.po_number
                LEFT JOIN purchasing.po_line l ON l.po_id = o.id AND l.line_no = r.line_no
                WHERE v.exception_id = :e ORDER BY r.id""", {"e": row["id"]}):
            where = f"{m['po_number']} line {m['line_no']} {m['sku']}"
            unit = m["invoiced_minor"] // m["invoiced"] if m["invoiced"] else None
            out["rows"] += [
                [f"{where}: quantity", m["ordered"], m["invoiced"], m["received"], m["payable_quantity"]],
                [f"{where}: unit price", _money(m["po_price"], m["currency"]) if m["po_price"] is not None else "",
                 _money(unit, m["currency"]) if unit is not None else "", "", ""],
                [f"{where}: amount", _money(m["po_price"] * m["ordered"], m["currency"]) if m["po_price"] is not None
                 else "", _money(m["invoiced_minor"], m["currency"]), "", _money(m["payable_minor"], m["currency"])]]
        return out
    ev = row.get("evidence") or {}
    if row["type"] == "freight_vs_accrual" and isinstance(ev.get("billedUsdMinor"), int):
        b, a = ev["billedUsdMinor"], ev.get("accruedUsdMinor")
        return {"columns": ["", "Accrued", "Billed", "Difference"],
                "rows": [["Freight", _money(a, "USD"), _money(b, "USD"),
                          _money(b - a, "USD") if isinstance(a, int) else ""]]}
    if row.get("amount_minor") is not None:
        return {"columns": ["", "At risk"], "rows": [[row["title"], _money(row["amount_minor"], row.get("currency"))]]}
    return {"columns": [], "rows": []}


def policy_reason(db: Executor, row: dict) -> dict:
    """What the decision rights (day 23) say about settling this without a person, for one call."""
    t = row["type"]
    if t in decision_rights.NEVER_ALONE:
        return {"alone": False, "reason": f"Never settled without a person: {decision_rights.NEVER_ALONE[t]}."}
    if t not in decision_rights.LIMITS:
        return {"alone": False, "reason": f"{t} is not in the decision rights, so a person always decides."}
    try:
        f = triage_repo.facts(db, row)
    except triage_repo.Refused as e:
        return {"alone": False, "reason": f"The decision rights could not read its numbers ({e}), so a person decides."}
    v = decision_rights.per_call(t, f["varianceBp"], f["amountUsdMinor"])
    if not v.allowed:
        return {"alone": False, "reason": f"Outside the decision rights: {v.reason}.", "varianceBp": f["varianceBp"],
                "amountUsdMinor": f["amountUsdMinor"]}
    return {"alone": True, "reason": f"Inside the per-call limits ({v.reason}); it reached a person because the "
                                     "agent proposed instead of settling, or a count or the daily cap stopped it.",
            "policyId": v.policy_id, "varianceBp": f["varianceBp"], "amountUsdMinor": f["amountUsdMinor"]}


def facts(db: Executor, row: dict, approval: dict, proposal: dict) -> dict:
    """Everything the person judges, without anything that changes by itself over time. Hashed."""
    body = proposal["body"]
    earlier = [{"recordId": r["id"], "kind": r["kind"], "by": r["actor"], "note": r["body"].get("note", ""),
                "at": r["body"].get("at")}
               for r in triage_repo.records(db, row["id"])
               if r["kind"] in ("escalation", "rejection") and r["id"] > proposal["id"]]
    return {
        "exception": {"id": row["id"], "type": row["type"], "typeTitle": taxonomy.get(row["type"]).title,
                      "title": row["title"], "status": row["status"], "owner": row["owner_role"],
                      "supplier": row.get("supplier_code"), "po": row.get("po_number"),
                      "shipment": row.get("shipment_ref"), "amountMinor": row.get("amount_minor"),
                      "currency": row.get("currency"), "detail": row.get("detail") or ""},
        "approval": {"id": approval["id"], "requiredRole": approval["required_role"], "reason": approval["reason"],
                     "requestedBy": approval["requested_by"]},
        "proposal": {"recordId": proposal["id"], "hash": proposal["hash"], "by": proposal["actor"],
                     "model": body.get("model", ""), "resolution": body["resolution"], "details": body["details"],
                     "reasoning": body["reasoning"], "leftForApprover": body.get("leftForApprover", []),
                     "at": body.get("at")},
        "evidence": [describe_ref(db, ref) for ref in proposal["evidence"]],
        "diff": diff(db, row),
        "policy": policy_reason(db, row),
        "onApprove": rights.what_happens(body["resolution"], body["details"], row.get("currency"), row["type"]),
        "earlier": earlier,
    }


def packet_hash(f: dict) -> str:
    return decision_record.chain_hash(decision_record.GENESIS, f)


def similar(db: Executor, row: dict, now: datetime, limit: int = 5) -> list[dict]:
    """Closed exceptions of the same type in the last year, this supplier's first, with who decided."""
    rows = db.execute("""
        SELECT e.id, e.title, e.supplier_code, e.resolution, e.resolved_at, e.resolved_by, e.amount_minor, e.currency,
               (SELECT d.actor FROM ops.decision_record d WHERE d.exception_id = e.id
                  AND d.kind = ANY(CAST(:kinds AS text[])) ORDER BY d.id DESC LIMIT 1) AS decided_by,
               (SELECT d.kind FROM ops.decision_record d WHERE d.exception_id = e.id
                  AND d.kind = ANY(CAST(:kinds AS text[])) ORDER BY d.id DESC LIMIT 1) AS decided_as
        FROM ops.exception e
        WHERE e.type = :t AND e.id <> :i AND e.status IN ('resolved', 'dismissed') AND e.resolved_at >= :since
        ORDER BY (e.supplier_code IS NOT DISTINCT FROM :sup) DESC, e.resolved_at DESC, e.id DESC
        LIMIT :n""",
        {"t": row["type"], "i": row["id"], "since": now - timedelta(days=SIMILAR_DAYS),
         "sup": row.get("supplier_code"), "n": limit, "kinds": "{" + ",".join(DECIDED_KINDS) + "}"})
    out = []
    for r in rows:
        by = r["decided_by"] or r["resolved_by"]
        out.append({"ref": f"exception:{r['id']}", "title": r["title"], "resolution": r["resolution"],
                    "amount": _money(r["amount_minor"], r["currency"]) if r["amount_minor"] is not None else "",
                    "sameSupplier": r["supplier_code"] == row.get("supplier_code"),
                    "decidedBy": by, "how": (r["decided_as"] or "resolved directly").replace("_", " "),
                    "resolvedAt": exceptions_repo._row({"resolved_at": r["resolved_at"]})["resolved_at"].isoformat()})
    return out


def crops(db: Executor, evidence: list[str], presign: Callable[[str, str], str] | None) -> list[dict]:
    """Where on the page each cited value is: BDA's page and box, and a short-lived link to the file."""
    wanted: list[tuple[int, str]] = []               # (document, path or a line prefix ending in '.')
    for ref in evidence:
        try:
            kind, key = tools.parse_ref(ref)
        except ValueError:
            continue
        if kind == "field":
            doc, path = key.split("/", 1)
            wanted.append((int(doc), path))
        elif kind in ("invoice_line", "packing_line"):
            doc, n = key.split("/", 1)
            if doc.isdigit() and n.isdigit():
                wanted.append((int(doc), f"line_items[{int(n) - 1}]."))
    out, seen = [], set()
    for doc, path in wanted:
        cond = "f.path LIKE :p" if path.endswith(".") else "f.path = :p"
        for f in db.execute(f"""
                SELECT f.document_id, f.path, f.value, f.confidence, f.page, f.bbox, d.file_name, d.content_type,
                       d.s3_bucket, d.s3_key
                FROM docs.extracted_field f JOIN docs.document d ON d.id = f.document_id
                WHERE f.document_id = :d AND {cond} AND f.bbox IS NOT NULL AND f.page IS NOT NULL
                ORDER BY f.path""", {"d": doc, "p": path.replace("_", "\\_") + "%" if path.endswith(".") else path}):
            if (f["document_id"], f["path"]) in seen or \
                    (path.endswith(".") and f["path"][len(path):] not in LINE_FIELDS):
                continue
            seen.add((f["document_id"], f["path"]))
            box = exceptions_repo._json(f["bbox"])
            out.append({"documentId": f["document_id"], "fileName": f["file_name"], "contentType": f["content_type"],
                        "path": f["path"], "value": f["value"],
                        "confidence": float(f["confidence"]) if f["confidence"] is not None else None,
                        "page": f["page"], "box": {k: float(box[k]) for k in ("left", "top", "width", "height")},
                        "url": presign(f["s3_bucket"], f["s3_key"]) if presign else None})
    return out[:24]


def packet(db: Executor, exception_id: int, actor: lifecycle.Actor, *, now: datetime | None = None,
           presign: Callable[[str, str], str] | None = None) -> dict:
    """What the approver sees. Raises NotFound, or rights.Refused('state') when nothing waits."""
    now = now or _now()
    row = exceptions_repo.get(db, exception_id)
    a = latest_approval(db, exception_id)
    if a is None:
        raise rights.Refused("no approval has been asked for on this exception", "state")
    proposal = _record(db, a["proposal_record_id"])
    f = facts(db, row, a, proposal)
    can, why_not = a["status"] == "pending", ""
    if can:
        try:
            rights.may_decide(actor_id=actor.id, actor_kind=actor.kind, roles=actor.roles,
                              required=a["required_role"], requested_by=a["requested_by"])
        except rights.Refused as e:
            can, why_not = False, str(e)
    else:
        why_not = f"{a['status']} by {a['decided_by']}"
    risk, _ = at_risk(db, row)
    return {**f, "packetHash": packet_hash(f), "status": a["status"], "canDecide": can, "whyNot": why_not,
            "canEscalate": can and a["required_role"] != "controller",
            "atRiskUsdMinor": risk, "limitUsdMinor": rights.APPROVER_LIMIT_USD_MINOR,
            "resolutions": [{"code": r, "needs": list(taxonomy.RESOLUTIONS[r])}
                            for r in taxonomy.get(row["type"]).resolutions if r not in tools.NOT_PROPOSABLE],
            "similar": similar(db, row, now), "crops": crops(db, proposal["evidence"], presign),
            "view": lifecycle.view(row, now)}


# ---- the person's decision ----------------------------------------------------------------------------

DEBIT_NOTE_DECIDED = ("approved", "applied")


def one_debit_note_path(db: Executor, exception_id: int, ref: str | None) -> None:
    """A debit note module 3 drafted (day 13) is decided there and only there: that is where the
    person who drafted it can't approve it and where the credit is applied to the next PO. An
    approval here may only record a note that was already approved there, by its own number."""
    notes = db.execute("""SELECT note_number, status FROM matching.debit_note WHERE exception_id = :e
                          ORDER BY id DESC""", {"e": exception_id})
    if ref:
        other = db.execute("""SELECT note_number, exception_id FROM matching.debit_note WHERE note_number = :n""",
                           {"n": ref})
        if other and other[0]["exception_id"] != exception_id:
            raise rights.Refused(f"debit note {ref} belongs to another exception", "invalid")
    if not notes:
        return
    n = notes[0]
    if n["status"] == "rejected":
        raise rights.Refused(f"debit note {n['note_number']} was rejected on the debit notes screen; "
                             "choose another resolution", "state")
    if n["status"] not in DEBIT_NOTE_DECIDED:
        raise rights.Refused(f"debit note {n['note_number']} is decided on the debit notes screen, where the credit "
                             "is applied; decide it there first", "state")
    if ref != n["note_number"]:
        raise rights.Refused(f"this exception's debit note is {n['note_number']}, not {ref}", "invalid")


def decide(db: Executor, exception_id: int, actor: lifecycle.Actor, *, decision: str, packet_hash_seen: str,
           note: str = "", fills: dict | None = None, resolution: str | None = None, details: dict | None = None,
           now: datetime | None = None) -> dict:
    """Record a person's decision. Returns {"approvalId", "decisionRecordId", "token", "output", "repeat"}.

    Raises rights.Refused (kind 'changed' when the packet is no longer what the person saw), or NotFound."""
    now = now or _now()
    note = (note or "").strip()
    with db.transaction() as tx:
        rows = tx.execute("SELECT * FROM ops.exception WHERE id = :i FOR UPDATE", {"i": exception_id})
        if not rows:
            raise exceptions_repo.NotFound(f"exception {exception_id} not found")
        row = exceptions_repo._row(rows[0])
        a = latest_approval(tx, exception_id, lock=True)
        if a is None:
            raise rights.Refused("no approval has been asked for on this exception", "state")
        if a["status"] != "pending":
            if a["decided_by"] == actor.id and rights.STATUS.get(decision) == a["status"] \
                    and a["packet_hash"] == packet_hash_seen:
                rec = _record(tx, a["decision_record_id"])      # a retry of the same decision: resend only
                return {"approvalId": a["id"], "decisionRecordId": rec["id"], "token": a["task_token"],
                        "output": output(a, rec), "repeat": True, "resumed": a["resumed_at"] is not None}
            raise rights.Refused(f"this approval was already {a['status']} by {a['decided_by']}", "state")
        rights.may_decide(actor_id=actor.id, actor_kind=actor.kind, roles=actor.roles,
                          required=a["required_role"], requested_by=a["requested_by"])
        if decision == "escalate":
            rights.can_escalate(a["required_role"])
        proposal = _record(tx, a["proposal_record_id"])
        f = facts(tx, row, a, proposal)
        seen = packet_hash(f)
        if packet_hash_seen != seen:
            raise rights.Refused("what you were shown has changed since you opened it; look at it again", "changed")
        result = rights.outcome(decision=decision, exception_type=row["type"], proposal=proposal["body"], fills=fills,
                                resolution=resolution, details=details, note=note)
        if result is not None:
            risk, _ = at_risk(tx, row)
            rights.edit_within_limit(actor.roles, approved_usd(result.details, row, risk))
            if result.resolution == "debit_note":
                one_debit_note_path(tx, row["id"], (result.details or {}).get("debit_note_ref"))
        kind = rights.RECORD_KIND[decision]
        body = {"kind": kind, "decision": decision, "exceptionId": row["id"], "exceptionType": row["type"],
                "proposalRecordId": proposal["id"], "proposalHash": proposal["hash"], "approvalId": a["id"],
                "requiredRole": a["required_role"], "decidedBy": actor.id, "roles": list(actor.roles),
                "note": note, "packetHash": seen, "at": now}
        if decision == "approve":
            body.update(resolution=result.resolution, details=result.details)
        elif decision == "edit":
            body.update(proposed={"resolution": proposal["body"]["resolution"],
                                  "details": proposal["body"]["details"]},
                        approved={"resolution": result.resolution, "details": result.details},
                        changed=list(result.changed), resolution=result.resolution)
        elif decision == "escalate":
            body.update(escalatedTo="controller", packet=f)
        rec = triage_repo.append(tx, row["id"], kind, actor, body, proposal["evidence"], now)
        tx.execute("""UPDATE ops.approval SET status = :s, decided_by = :by, decided_roles = CAST(:roles AS text[]),
                          decided_at = :now, decision_record_id = :rec, packet_hash = :h WHERE id = :i""",
                   {"s": rights.STATUS[decision], "by": actor.id, "roles": "{" + ",".join(actor.roles) + "}",
                    "now": now, "rec": rec["id"], "h": seen, "i": a["id"]})
        meta = {"decidedBy": actor.id, "approvalId": a["id"], "decisionRecordId": rec["id"]}
        if decision in ("approve", "edit"):
            ev = lifecycle.Event("approve", note=note or f"Approved by {actor.id}", resolution=result.resolution,
                                 details={**result.details, **meta, "changed": list(result.changed)})
        elif decision == "reject":
            ev = lifecycle.Event("reject", note=note, details=meta)
        else:
            ev = lifecycle.Event("comment", note=f"Escalated to the controller by {actor.id}: {note}", details=meta)
        exceptions_repo.act(tx, row["id"], ev, APPROVALS, now)
        decided = _approval(tx.execute("SELECT * FROM ops.approval WHERE id = :i", {"i": a["id"]})[0])
        return {"approvalId": a["id"], "decisionRecordId": rec["id"], "token": a["task_token"],
                "output": output(decided, _record(tx, rec["id"])), "repeat": False, "resumed": False}
