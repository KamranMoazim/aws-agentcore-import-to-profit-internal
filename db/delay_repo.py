"""Day 7: is the shipment late (rules), whose orders does it hurt (arithmetic), and the agent's
draft that a person approves or rejects. Nothing here talks to a customer."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

from db.executor import Executor
from db.purchasing_repo import NotFound
from db.tracking_repo import parse_ts, raise_flag, shipment
from truemargin.logistics import delays
from truemargin.logistics.delays import Delay, local_date
from truemargin.logistics.milestones import Milestone


class Invalid(ValueError):
    pass


# ---- what the rules need ------------------------------------------------------------------

def eta_history(db: Executor, shipment_ref: str) -> list[date]:
    """Each ETA the carrier published, as a day at the port, first one first. The first change
    also tells us the ETA before it (the booking's), which counts as the original."""
    s = shipment(db, shipment_ref)
    rows = db.execute("""SELECT eta, previous_eta, utc_offset_min FROM logistics.eta_change
                         WHERE shipment_id = :s ORDER BY observed_at, id""", {"s": s["id"]})
    out: list[date] = []
    for i, r in enumerate(rows):
        off = r["utc_offset_min"]
        if i == 0 and r["previous_eta"] is not None:
            out.append(local_date(parse_ts(r["previous_eta"]), off))
        d = local_date(parse_ts(r["eta"]), off)
        if not out or out[-1] != d:
            out.append(d)
    if not out and s["eta_current"] is not None:
        out.append(local_date(parse_ts(s["eta_current"]), None))
    return out


def _first_event(db: Executor, shipment_id: int, code: str) -> dict | None:
    rows = db.execute("""SELECT e.occurred_at, e.utc_offset_min, e.vessel, e.locode
                         FROM logistics.milestone_event e JOIN logistics.container c ON c.id = e.container_id
                         WHERE c.shipment_id = :s AND e.code = :code AND NOT e.invalidated
                         ORDER BY e.occurred_at LIMIT 1""", {"s": shipment_id, "code": code})
    return rows[0] if rows else None


def _day(ev: dict | None) -> date | None:
    return local_date(parse_ts(ev["occurred_at"]), ev["utc_offset_min"]) if ev else None


def assess(db: Executor, shipment_ref: str) -> Delay:
    s = shipment(db, shipment_ref)
    loaded = _first_event(db, s["id"], Milestone.LOADED.value)
    ports = db.execute("""SELECT DISTINCT e.locode, min(e.occurred_at) AS first_at
                          FROM logistics.milestone_event e JOIN logistics.container c ON c.id = e.container_id
                          WHERE c.shipment_id = :s AND e.code LIKE 'transshipment_%' AND NOT e.invalidated
                            AND e.locode IS NOT NULL
                          GROUP BY e.locode ORDER BY first_at""", {"s": s["id"]})
    booked_vessel = None
    if s["vessel"]:
        booked_vessel = s["vessel"]
    return delays.assess(
        shipment_ref=shipment_ref, etas=eta_history(db, shipment_ref),
        booked_etd=_as_date(s["etd"]), booked_vessel=booked_vessel,
        loaded_vessel=loaded["vessel"] if loaded else None,
        departed_on=_day(_first_event(db, s["id"], Milestone.DEPARTED.value)),
        full_in_on=_day(_first_event(db, s["id"], Milestone.FULL_IN.value)),
        transshipment_ports=tuple(r["locode"] for r in ports))


def _as_date(v) -> date | None:
    if v is None or isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def last_delay(db: Executor, shipment_ref: str) -> dict | None:
    rows = db.execute("""SELECT d.* FROM logistics.delay d JOIN logistics.shipment s ON s.id = d.shipment_id
                         WHERE s.shipment_ref = :r ORDER BY d.id DESC LIMIT 1""", {"r": shipment_ref})
    return rows[0] if rows else None


def _as_delay(row: dict, ref: str) -> Delay:
    return Delay(ref, _as_date(row["original_eta"]), _as_date(row["current_eta"]), row["slip_days"],
                 row["severity"], ())


def detect(db: Executor, shipment_ref: str) -> tuple[Delay, int | None]:
    """Assess, and record the delay when it is news: late for the first time, worse than the
    last one people were told about, or a further slip of LATE_DAYS. Returns (delay, new id)."""
    d = assess(db, shipment_ref)
    prev = last_delay(db, shipment_ref)
    if not delays.worse(_as_delay(prev, shipment_ref) if prev else None, d):
        return d, None
    s = shipment(db, shipment_ref)
    rows = db.execute("""
        INSERT INTO logistics.delay (shipment_id, delay_key, severity, slip_days, original_eta, current_eta, reasons)
        VALUES (:s, :k, :sev, :slip, :o, :c, :r) ON CONFLICT (delay_key) DO NOTHING RETURNING id""",
                      {"s": s["id"], "k": d.key, "sev": d.severity, "slip": d.slip_days, "o": d.original_eta,
                       "c": d.current_eta, "r": [x for x in d.as_dict()["reasons"]]})
    if not rows:
        return d, None
    raise_flag(db, key=d.key, shipment_ref=shipment_ref, code="shipment_delayed",
               message=f"{shipment_ref} is {d.severity}: arrives {d.current_eta}, {d.slip_days} days after the "
                       f"first ETA ({d.original_eta})", evidence=d.as_dict(), exception_type="shipment_delayed")
    return d, rows[0]["id"]


# ---- what is on the box -------------------------------------------------------------------

@dataclass(frozen=True)
class Inbound:
    units: dict[str, int]          # SKU -> units in base UoM, ordered on the shipment's POs
    unmapped: tuple[str, ...]      # supplier codes with no confirmed SKU (day 4): not counted


def inbound(db: Executor, shipment_ref: str) -> Inbound:
    s = shipment(db, shipment_ref)
    rows = db.execute("""
        SELECT i.code, k.sku, l.quantity, m.base_per_uom
        FROM logistics.shipment_po sp
        JOIN purchasing.po_line l ON l.po_id = sp.purchase_order_id
        JOIN master.supplier_item i ON i.id = l.supplier_item_id
        LEFT JOIN master.sku_mapping m ON m.supplier_item_id = i.id AND m.retired_at IS NULL
        LEFT JOIN master.sku k ON k.id = m.sku_id
        WHERE sp.shipment_id = :s ORDER BY i.code""", {"s": s["id"]})
    units: dict[str, int] = {}
    unmapped = []
    for r in rows:
        if r["sku"] is None:
            unmapped.append(r["code"])
            continue
        units[r["sku"]] = units.get(r["sku"], 0) + r["quantity"] * r["base_per_uom"]
    return Inbound(units, tuple(dict.fromkeys(unmapped)))


# ---- the impact record and its review -----------------------------------------------------

def save_impact(db: Executor, delay_id: int, facts: dict) -> int:
    rows = db.execute("""INSERT INTO logistics.delay_impact (delay_id, facts) VALUES (:d, :f)
                         ON CONFLICT (delay_id) DO UPDATE SET facts = EXCLUDED.facts
                         WHERE logistics.delay_impact.status IN ('computed', 'agent_failed')
                         RETURNING id""", {"d": delay_id, "f": facts})
    if not rows:
        raise Invalid(f"delay {delay_id} already has a draft; it is not recomputed")
    return rows[0]["id"]


def save_draft(db: Executor, impact_id: int, draft: dict | None, *, failed: str | None = None) -> str:
    if draft is None:
        status = "agent_failed"
        body = {"summary": "", "customerMessage": "", "actions": [], "problems": [failed or "agent failed"]}
    else:
        status = "drafted" if not draft["problems"] else "draft_refused"
        body = draft
    db.execute("""UPDATE logistics.delay_impact SET draft = :d, status = :st
                  WHERE id = :i AND status IN ('computed', 'agent_failed')""",
               {"d": body, "st": status, "i": impact_id})
    return status


def review(db: Executor, impact_id: int, *, decision: str, reviewer_arn: str, note: str = "") -> dict:
    """A person approves the draft (to send it themselves) or rejects it. Approving a draft the
    checks refused is not possible; the database says so too."""
    if decision not in ("approved", "rejected"):
        raise Invalid("decision is approved or rejected")
    rows = db.execute("SELECT status FROM logistics.delay_impact WHERE id = :i", {"i": impact_id})
    if not rows:
        raise NotFound(f"delay impact {impact_id} not found")
    st = rows[0]["status"]
    if st in ("approved", "rejected"):
        raise Invalid(f"already {st}")
    if decision == "approved" and st != "drafted":
        raise Invalid(f"a draft in status {st} can't be approved, only rejected")
    db.execute("""UPDATE logistics.delay_impact SET status = :st, reviewed_by = :by, reviewed_at = now(),
                  review_note = :n WHERE id = :i""", {"st": decision, "by": reviewer_arn, "n": note, "i": impact_id})
    return get_impact(db, impact_id)


def get_impact(db: Executor, impact_id: int) -> dict:
    rows = db.execute("""SELECT i.*, d.delay_key, d.severity, d.slip_days, s.shipment_ref
                         FROM logistics.delay_impact i JOIN logistics.delay d ON d.id = i.delay_id
                         JOIN logistics.shipment s ON s.id = d.shipment_id WHERE i.id = :i""", {"i": impact_id})
    if not rows:
        raise NotFound(f"delay impact {impact_id} not found")
    return _row(rows[0])


def impacts(db: Executor, shipment_ref: str) -> list[dict]:
    rows = db.execute("""SELECT i.*, d.delay_key, d.severity, d.slip_days, s.shipment_ref
                         FROM logistics.delay_impact i JOIN logistics.delay d ON d.id = i.delay_id
                         JOIN logistics.shipment s ON s.id = d.shipment_id
                         WHERE s.shipment_ref = :r ORDER BY i.id""", {"r": shipment_ref})
    return [_row(r) for r in rows]


def _row(r: dict) -> dict:
    def j(v):
        return json.loads(v) if isinstance(v, str) else v
    return {"id": r["id"], "shipmentRef": r["shipment_ref"], "delayKey": r["delay_key"], "severity": r["severity"],
            "slipDays": r["slip_days"], "status": r["status"], "facts": j(r["facts"]), "draft": j(r["draft"]),
            "reviewedBy": r["reviewed_by"], "reviewedAt": str(r["reviewed_at"]) if r["reviewed_at"] else None,
            "reviewNote": r["review_note"]}
