"""Containers, bills of lading, milestone events and the waits on them (day 6).

The state of a container is recomputed from its whole event log each time an event arrives
(``milestones.Track``), then stored on the container row for reading. Workflow waits are task
tokens in ``logistics.milestone_wait``; ``release`` deletes and returns the ones a state now
satisfies, so each token goes back to Step Functions exactly once.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from db.executor import DatabaseError, Executor
from db.purchasing_repo import NotFound
from truemargin import containers as box_types
from truemargin.logistics import bills_of_lading, container_numbers
from truemargin.logistics.milestones import ORDER, Event, Milestone, Track


class Invalid(ValueError):
    pass


def utc(dt: datetime | None) -> datetime | None:
    """The Data API sends timestamps without an offset, so everything goes in as UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without a time zone: {dt}")
    return dt.astimezone(timezone.utc)


def offset_minutes(dt: datetime) -> int:
    off = dt.utcoffset()
    return int(off.total_seconds() // 60) if off is not None else 0


def parse_ts(v) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def parse_date(v) -> date | None:
    if v is None or isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


# ---- shipment side -------------------------------------------------------------------------

def shipment(db: Executor, shipment_ref: str) -> dict:
    rows = db.execute("SELECT * FROM logistics.shipment WHERE shipment_ref = :r", {"r": shipment_ref})
    if not rows:
        raise NotFound(f"shipment {shipment_ref} not found")
    return rows[0]


def record_bills(db: Executor, shipment_ref: str, *, carrier_scac: str | None, mbl: str | None,
                 hbl: str | None = None, vessel: str | None = None, voyage: str | None = None,
                 isf_filed_at: datetime | None = None, eta: datetime | None = None,
                 mode: str = "FCL") -> bills_of_lading.TrackingRequest | None:
    """Store what the forwarder sent about the carrier side. Returns what to track with, or
    None when only the house B/L is known (stored, and nothing is sent to the tracker)."""
    s = shipment(db, shipment_ref)
    scac = bills_of_lading.scac(carrier_scac) if carrier_scac else None
    mbl_n = bills_of_lading.normalize(mbl) if mbl else None
    hbl_n = bills_of_lading.normalize(hbl) if hbl else None
    try:
        req = bills_of_lading.tracking_request(mbl=mbl_n, hbl=hbl_n, carrier_scac=scac)
    except bills_of_lading.Invalid as e:
        if mbl_n:            # a master B/L that is wrong is refused, not stored
            raise Invalid(str(e)) from e
        req = None
    try:
        db.execute("""
            UPDATE logistics.shipment SET mode = :mode, carrier_scac = :scac, mbl_number = :mbl, hbl_number = :hbl,
                   vessel = COALESCE(:vessel, vessel), voyage = COALESCE(:voyage, voyage),
                   isf_filed_at = COALESCE(:isf, isf_filed_at),
                   eta_original = COALESCE(eta_original, :eta), eta_current = COALESCE(:eta, eta_current)
            WHERE id = :id""",
                   {"mode": mode, "scac": scac, "mbl": mbl_n, "hbl": hbl_n, "vessel": vessel, "voyage": voyage,
                    "isf": utc(isf_filed_at), "eta": utc(eta), "id": s["id"]})
    except DatabaseError as e:
        raise Invalid(f"the database refused the bills of lading: {e}") from e
    return req


def save_tracking_request(db: Executor, shipment_ref: str, *, provider_id: str | None, request_type: str,
                          request_number: str, scac: str | None, status: str,
                          failed_reason: str | None = None, provider_shipment_id: str | None = None) -> int:
    s = shipment(db, shipment_ref)
    rows = db.execute("""
        INSERT INTO logistics.tracking_request (shipment_id, provider_id, request_type, request_number, scac,
                                                status, failed_reason, provider_shipment_id)
        VALUES (:s, :pid, :t, :n, :scac, :st, :fr, :psid)
        ON CONFLICT (provider, provider_id) DO UPDATE SET status = EXCLUDED.status,
            failed_reason = EXCLUDED.failed_reason,
            provider_shipment_id = COALESCE(EXCLUDED.provider_shipment_id, logistics.tracking_request.provider_shipment_id),
            updated_at = now()
        RETURNING id""",
                      {"s": s["id"], "pid": provider_id, "t": request_type, "n": request_number, "scac": scac,
                       "st": status, "fr": failed_reason, "psid": provider_shipment_id})
    return rows[0]["id"]


def update_tracking_request(db: Executor, provider_id: str, *, status: str, failed_reason: str | None,
                            provider_shipment_id: str | None) -> dict | None:
    rows = db.execute("""
        UPDATE logistics.tracking_request tr SET status = :st, failed_reason = :fr,
               provider_shipment_id = COALESCE(:psid, provider_shipment_id), updated_at = now()
        FROM logistics.shipment s
        WHERE tr.provider_id = :pid AND s.id = tr.shipment_id
        RETURNING tr.id, s.shipment_ref, tr.request_type, tr.request_number""",
                      {"st": status, "fr": failed_reason, "psid": provider_shipment_id, "pid": provider_id})
    return rows[0] if rows else None


def open_tracking_requests(db: Executor) -> list[dict]:
    return db.execute("""
        SELECT tr.*, s.shipment_ref FROM logistics.tracking_request tr JOIN logistics.shipment s ON s.id = tr.shipment_id
        WHERE tr.status IN ('pending', 'awaiting_manifest', 'created') ORDER BY tr.id""")


def record_eta(db: Executor, shipment_ref: str, eta: datetime, *, observed_at: datetime, source: str,
               source_event_id: str) -> dict | None:
    """Keep every ETA the carrier publishes. Returns the change, or None for a repeat."""
    s = shipment(db, shipment_ref)
    rows = db.execute("""
        INSERT INTO logistics.eta_change (shipment_id, eta, previous_eta, observed_at, source, source_event_id,
                                          utc_offset_min)
        VALUES (:s, :eta, :prev, :obs, :src, :sid, :off)
        ON CONFLICT (source, source_event_id) DO NOTHING RETURNING id""",
                      {"s": s["id"], "eta": utc(eta), "prev": utc(parse_ts(s["eta_current"])),
                       "obs": utc(observed_at), "src": source, "sid": source_event_id,
                       "off": offset_minutes(eta) if eta.tzinfo else None})
    if not rows:
        return None
    db.execute("""UPDATE logistics.shipment SET eta_current = :eta, eta_original = COALESCE(eta_original, :prev, :eta)
                  WHERE id = :s""", {"eta": utc(eta), "prev": utc(parse_ts(s["eta_current"])), "s": s["id"]})
    return {"shipment_ref": shipment_ref, "eta": eta, "previous_eta": parse_ts(s["eta_current"])}


def shipment_for_bill(db: Executor, number: str | None) -> str | None:
    if not number:
        return None
    rows = db.execute("""SELECT shipment_ref FROM logistics.shipment WHERE mbl_number = :n OR hbl_number = :n
                         ORDER BY id DESC LIMIT 1""", {"n": bills_of_lading.normalize(number)})
    return rows[0]["shipment_ref"] if rows else None


# ---- containers ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Container:
    id: int
    shipment_id: int
    shipment_ref: str
    number: str
    container_type: str
    state: Milestone
    last_free_day: date | None


def _container(r: dict) -> Container:
    return Container(r["id"], r["shipment_id"], r["shipment_ref"], r["container_number"], r["container_type"],
                     Milestone(r["state"]), parse_date(r.get("last_free_day")))


_SELECT = """SELECT c.*, s.shipment_ref FROM logistics.container c
             JOIN logistics.shipment s ON s.id = c.shipment_id"""


def add_container(db: Executor, shipment_ref: str, number: str, *, container_type: str | None = None,
                  seal_number: str = "") -> Container:
    try:
        cn = container_numbers.parse(number)
    except container_numbers.InvalidContainerNumber as e:
        raise Invalid(str(e)) from e
    s = shipment(db, shipment_ref)
    box = box_types.get(container_type).code if container_type else s["container_type"]
    try:
        rows = db.execute("""
            INSERT INTO logistics.container (shipment_id, container_number, container_type, seal_number)
            VALUES (:s, :n, :t, :seal)
            ON CONFLICT (shipment_id, container_number) DO UPDATE SET seal_number =
                CASE WHEN EXCLUDED.seal_number = '' THEN logistics.container.seal_number ELSE EXCLUDED.seal_number END
            RETURNING id""", {"s": s["id"], "n": cn.text, "t": box, "seal": seal_number.strip().upper()})
    except DatabaseError as e:
        raise Invalid(f"the database refused container {cn}: {e}") from e
    return get_container(db, rows[0]["id"])


def get_container(db: Executor, container_id: int) -> Container:
    rows = db.execute(_SELECT + " WHERE c.id = :id", {"id": container_id})
    if not rows:
        raise NotFound(f"container {container_id} not found")
    return _container(rows[0])


def containers(db: Executor, shipment_ref: str) -> list[Container]:
    return [_container(r) for r in db.execute(_SELECT + " WHERE s.shipment_ref = :r ORDER BY c.id",
                                              {"r": shipment_ref})]


def container_by_number(db: Executor, number: str) -> Container | None:
    """Boxes are reused voyage after voyage. An event belongs to the newest booking of that box
    that hasn't come back empty yet."""
    rows = db.execute(_SELECT + """ WHERE c.container_number = :n
                      ORDER BY (c.state = 'empty_in'), c.id DESC LIMIT 1""",
                      {"n": container_numbers.normalize(number)})
    return _container(rows[0]) if rows else None


def set_execution(db: Executor, container_id: int, name: str) -> None:
    db.execute("UPDATE logistics.container SET execution_name = :n WHERE id = :id", {"n": name, "id": container_id})


def set_provider_id(db: Executor, container_id: int, provider_container_id: str) -> None:
    db.execute("UPDATE logistics.container SET provider_container_id = :p WHERE id = :id",
               {"p": provider_container_id, "id": container_id})


def set_last_free_day(db: Executor, container_id: int, lfd: date | None, source: str) -> None:
    """A date the terminal publishes beats one computed from a tariff; a computed one never
    overwrites the terminal's."""
    db.execute("""UPDATE logistics.container SET last_free_day = :d, lfd_source = :src
                  WHERE id = :id AND (:src = 'terminal' OR lfd_source IS DISTINCT FROM 'terminal')""",
               {"d": lfd, "src": source, "id": container_id})


# ---- events ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Ingested:
    container: Container
    outcome: str                     # new, duplicate, invalidates
    before: Milestone
    after: Milestone
    released: list[tuple[str, str]]  # (milestone, task token) to send back to Step Functions

    @property
    def moved(self) -> bool:
        return self.after != self.before


def record_event(db: Executor, container_id: int, e: Event) -> str:
    rows = db.execute("""
        INSERT INTO logistics.milestone_event (container_id, source, source_event_id, code, occurred_at,
                                               utc_offset_min, locode, vessel, voyage, invalidated)
        VALUES (:c, :src, :sid, :code, :at, :off, :loc, :vessel, :voyage, :inv)
        ON CONFLICT (container_id, source, source_event_id) DO NOTHING RETURNING id""",
                      {"c": container_id, "src": e.source, "sid": e.event_id, "code": e.code,
                       "at": utc(e.occurred_at), "off": offset_minutes(e.occurred_at), "loc": e.locode,
                       "vessel": e.vessel, "voyage": e.voyage,
                       "inv": e.invalidated})
    if rows:
        return "new"
    if e.invalidated:
        upd = db.execute("""UPDATE logistics.milestone_event SET invalidated = true
                            WHERE container_id = :c AND source = :src AND source_event_id = :sid AND NOT invalidated
                            RETURNING id""", {"c": container_id, "src": e.source, "sid": e.event_id})
        if upd:
            return "invalidates"
    return "duplicate"


def track(db: Executor, container_id: int) -> Track:
    t = Track()
    for r in db.execute("""SELECT * FROM logistics.milestone_event WHERE container_id = :c ORDER BY received_at, id""",
                        {"c": container_id}):
        at = parse_ts(r["occurred_at"]).astimezone(timezone(timedelta(minutes=r["utc_offset_min"])))
        t.events.append(Event(r["source"], r["source_event_id"], r["code"], at,
                              r["locode"], r["vessel"], r["voyage"], r["invalidated"]))
    return t


def ingest(db: Executor, container_id: int, e: Event) -> Ingested:
    before = get_container(db, container_id)
    outcome = record_event(db, container_id, e)
    state = track(db, container_id).state
    if state != before.state:
        db.execute("UPDATE logistics.container SET state = :s WHERE id = :id", {"s": state.value, "id": container_id})
    released = release(db, container_id, state)
    return Ingested(get_container(db, container_id), outcome, before.state, state, released)


def release(db: Executor, container_id: int, state: Milestone) -> list[tuple[str, str]]:
    """Delete and return every wait the state now satisfies. Only one caller gets each row."""
    done = [m.value for m in ORDER[:state.rank + 1]]
    names = {f"m{i}": v for i, v in enumerate(done)}
    rows = db.execute(f"""DELETE FROM logistics.milestone_wait WHERE container_id = :c
                          AND milestone IN ({", ".join(":" + k for k in names)})
                          RETURNING milestone, task_token""", {"c": container_id, **names})
    return [(r["milestone"], r["task_token"]) for r in rows]


def wait_for(db: Executor, container_id: int, milestone: Milestone, task_token: str) -> str | None:
    """Store the token, then look. Returns the token if the milestone is already reached and
    this call won the delete; the caller sends it back at once."""
    db.execute("""INSERT INTO logistics.milestone_wait (container_id, milestone, task_token) VALUES (:c, :m, :t)
                  ON CONFLICT (container_id, milestone) DO UPDATE SET task_token = EXCLUDED.task_token,
                  created_at = now()""", {"c": container_id, "m": milestone.value, "t": task_token})
    state = track(db, container_id).state
    if state.rank < milestone.rank:
        return None
    rows = db.execute("""DELETE FROM logistics.milestone_wait WHERE container_id = :c AND milestone = :m
                         AND task_token = :t RETURNING task_token""",
                      {"c": container_id, "m": milestone.value, "t": task_token})
    return rows[0]["task_token"] if rows else None


# ---- flags ----------------------------------------------------------------------------------

def raise_flag(db: Executor, *, key: str, shipment_ref: str, code: str, message: str,
               container_id: int | None = None, evidence: dict | None = None,
               exception_type: str | None = None, stage: str = "in_transit") -> bool:
    """Record something a person should look at. True when it is new. Also raised into the
    operations exception queue when that table exists (module 5); until then this is the list."""
    s = shipment(db, shipment_ref)
    rows = db.execute("""
        INSERT INTO logistics.tracking_flag (flag_key, shipment_id, container_id, code, message, evidence)
        VALUES (:k, :s, :c, :code, :msg, :ev) ON CONFLICT (flag_key) DO NOTHING RETURNING id""",
                      {"k": key, "s": s["id"], "c": container_id, "code": code, "msg": message,
                       "ev": evidence or {}})
    if rows and exception_queue_exists(db):
        try:
            db.execute("""
                INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, shipment_ref,
                                           evidence, raised_by, raised_at)
                VALUES (:k, :type, :stage, 'open', 'logistics', :title, :ref, :ev, 'tracking', now())
                ON CONFLICT (exception_key) DO NOTHING""",
                       {"k": key, "type": exception_type or code, "stage": stage, "title": message,
                        "ref": shipment_ref, "ev": evidence or {}})
        except DatabaseError:
            pass  # the flag above is the record; the queue's own rules may refuse a type it doesn't know
    return bool(rows)


def exception_queue_exists(db: Executor) -> bool:
    return bool(db.execute("SELECT to_regclass('ops.exception') IS NOT NULL AS ok")[0]["ok"])


def flags(db: Executor, shipment_ref: str) -> list[dict]:
    return db.execute("""SELECT f.flag_key, f.code, f.message, f.evidence, f.raised_at, c.container_number
                         FROM logistics.tracking_flag f JOIN logistics.shipment s ON s.id = f.shipment_id
                         LEFT JOIN logistics.container c ON c.id = f.container_id
                         WHERE s.shipment_ref = :r AND f.cleared_at IS NULL ORDER BY f.id""", {"r": shipment_ref})


# ---- reading -------------------------------------------------------------------------------

def timeline(db: Executor, shipment_ref: str) -> dict:
    s = shipment(db, shipment_ref)
    out = {
        "shipmentRef": shipment_ref, "mode": s["mode"], "carrierScac": s["carrier_scac"],
        "masterBl": s["mbl_number"], "houseBl": s["hbl_number"], "vessel": s["vessel"], "voyage": s["voyage"],
        "etaOriginal": s["eta_original"], "etaCurrent": s["eta_current"], "containers": [],
        "trackingRequests": [{"type": r["request_type"], "number": r["request_number"], "status": r["status"],
                              "failedReason": r["failed_reason"]}
                             for r in db.execute("""SELECT * FROM logistics.tracking_request WHERE shipment_id = :s
                                                    ORDER BY id""", {"s": s["id"]})],
        "flags": [{"code": f["code"], "message": f["message"], "container": f["container_number"]}
                  for f in flags(db, shipment_ref)],
    }
    for c in containers(db, shipment_ref):
        t = track(db, c.id)
        out["containers"].append({
            "number": c.number, "type": c.container_type, "state": c.state.value, "stateLabel": c.state.label,
            "lastFreeDay": c.last_free_day.isoformat() if c.last_free_day else None,
            "milestones": [{"milestone": m.value, "label": m.label,
                            "at": r.at.isoformat() if r.at else None, "implied": r.implied}
                           for m, r in t.reached().items()],
            "sideEvents": [{"code": e.code, "at": e.occurred_at.isoformat(), "locode": e.locode}
                           for e in t.side_events()],
            "receivedOutOfOrder": [e.code for e in t.out_of_order()],
        })
    return json.loads(json.dumps(out, default=str))
