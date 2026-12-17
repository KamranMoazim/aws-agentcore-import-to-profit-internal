"""What happens when tracking news arrives, whichever way it came (webhook or poll).

The handlers stay thin: they verify, fetch, and send task tokens back. Everything that touches
the database is here, so the same path is tested once with recorded payloads.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Callable

from db import tracking_repo as repo
from db.executor import Executor
from integrations.terminal49 import normalize
from integrations.terminal49.client import Terminal49, TrackingRequestResult
from integrations.terminal49.webhooks import Notification
from truemargin.logistics import free_time
from truemargin.logistics.milestones import Event, Milestone

StartExecution = Callable[[repo.Container], None]


@dataclass
class Applied:
    events: list[repo.Ingested] = field(default_factory=list)
    unknown_containers: list[str] = field(default_factory=list)
    etas: list[dict] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    tracking_request: dict | None = None

    @property
    def tokens(self) -> list[tuple[str, str, repo.Container]]:
        return [(m, t, i.container) for i in self.events for m, t in i.released]

    def summary(self) -> dict:
        return {"events": [{"container": i.container.number, "outcome": i.outcome, "state": i.after.value}
                           for i in self.events],
                "unknownContainers": self.unknown_containers, "etas": len(self.etas), "flags": self.flags,
                "released": [m for m, _, _ in self.tokens]}


def apply_event(db: Executor, number: str | None, e: Event, out: Applied) -> None:
    c = repo.container_by_number(db, number) if number else None
    if c is None:
        out.unknown_containers.append(number or "?")
        return
    ing = repo.ingest(db, c.id, e)
    out.events.append(ing)
    if ing.after.rank >= Milestone.DISCHARGED.rank and ing.container.last_free_day is None:
        discharged = repo.track(db, c.id).reached().get(Milestone.DISCHARGED)
        if discharged and discharged.at:
            day = local_day(discharged.at)
            repo.set_last_free_day(db, c.id, free_time.last_free_day(day, free_time.EXAMPLE_DEMURRAGE.free_days),
                                   "computed")


def local_day(at: datetime) -> date:
    """A port's calendar day: the event's own offset, which is the port's local time."""
    return at.date()


def apply_notification(db: Executor, n: Notification, *, client: Terminal49 | None = None,
                       start: StartExecution | None = None) -> Applied:
    out = Applied()
    parts = normalize.from_notification(n)
    for number, e in parts["events"]:
        apply_event(db, number, e, out)
    for eta in parts["etas"]:
        ref = repo.shipment_for_bill(db, eta.bill_of_lading)
        if ref:
            change = repo.record_eta(db, ref, eta.eta, observed_at=eta.at, source=normalize.SOURCE,
                                     source_event_id=eta.source_event_id)
            if change:
                out.etas.append(change)
    for lfd in parts["lfds"]:
        c = repo.container_by_number(db, lfd.container_number)
        if c:
            repo.set_last_free_day(db, c.id, lfd.last_free_day, "terminal")
    if parts["tracking_request"]:
        out.tracking_request = apply_tracking_request(db, _tr_from_resource(parts["tracking_request"]), out,
                                                      client=client, start=start)
    return out


def _tr_from_resource(r: dict) -> TrackingRequestResult:
    from integrations.terminal49.client import _tracking_request
    return _tracking_request(r)


def apply_tracking_request(db: Executor, tr: TrackingRequestResult, out: Applied, *,
                           client: Terminal49 | None = None, start: StartExecution | None = None) -> dict | None:
    row = repo.update_tracking_request(db, tr.id, status=tr.status, failed_reason=tr.failed_reason,
                                       provider_shipment_id=tr.shipment_id)
    if row is None:
        return None
    ref = row["shipment_ref"]
    if tr.status == "failed":
        s = repo.shipment(db, ref)
        hint = ""
        if s["hbl_number"] and row["request_number"] == s["hbl_number"]:
            hint = " That is the forwarder's house B/L; trackers need the carrier's master B/L."
        key = f"tracking_failed:{tr.id}"
        if repo.raise_flag(db, key=key, shipment_ref=ref, code="tracking_failed",
                           message=f"Terminal49 could not track {row['request_number']} ({tr.failed_reason}).{hint}",
                           evidence={"request_number": row["request_number"], "failed_reason": tr.failed_reason}):
            out.flags.append(key)
    if tr.status == "created" and tr.shipment_id and client is not None:
        discover_containers(db, ref, tr.shipment_id, client, start)
    return row


def discover_containers(db: Executor, shipment_ref: str, provider_shipment_id: str, client: Terminal49,
                        start: StartExecution | None) -> list[repo.Container]:
    """The carrier knows which boxes are on the bill. Add any we didn't have."""
    doc = client.shipment(provider_shipment_id)
    known = {c.number for c in repo.containers(db, shipment_ref)}
    added = []
    for r in doc.get("included", []):
        if r.get("type") != "container":
            continue
        number = (r.get("attributes") or {}).get("number")
        c = repo.add_container(db, shipment_ref, number)
        repo.set_provider_id(db, c.id, r["id"])
        if c.number not in known:
            added.append(c)
            if start:
                start(c)
    return added


def poll(db: Executor, client: Terminal49, *, start: StartExecution | None = None) -> Applied:
    """What the free plan allows: no webhooks, so ask. Same events, same ids, same path."""
    out = Applied()
    for tr in repo.open_tracking_requests(db):
        if tr["status"] != "created":
            apply_tracking_request(db, client.get_tracking_request(tr["provider_id"]), out,
                                   client=client, start=start)
    for row in db.execute("""SELECT c.id, c.container_number, c.provider_container_id FROM logistics.container c
                             WHERE c.provider_container_id IS NOT NULL AND c.state <> 'empty_in' ORDER BY c.id"""):
        for te in client.transport_events(row["provider_container_id"]):
            number, e = normalize.transport_event(te)
            apply_event(db, number or row["container_number"], e, out)
    return out


# ---- the container workflow's own steps ------------------------------------------------------

def overdue(db: Executor, container_id: int, milestone: Milestone, waited_s: int) -> dict:
    c = repo.get_container(db, container_id)
    attempts = 1 + len(db.execute("""SELECT 1 FROM logistics.tracking_flag WHERE container_id = :c
                                     AND code = 'milestone_overdue' AND evidence->>'milestone' = :m""",
                                  {"c": container_id, "m": milestone.value}))
    days = waited_s // 86400
    repo.raise_flag(db, key=f"overdue:{container_id}:{milestone.value}:{attempts}", shipment_ref=c.shipment_ref,
                    container_id=container_id, code="milestone_overdue",
                    message=f"{c.number}: no '{milestone.label}' after {days} more days (check {attempts}). "
                            f"Last known: {c.state.label}.",
                    evidence={"milestone": milestone.value, "attempt": attempts, "state": c.state.value})
    return {"attempts": attempts, "milestone": milestone.value}


def close_out(db: Executor, container_id: int, today: date | None = None) -> dict:
    """When the box is back (or asked for mid-way): demurrage and detention days so far, flagged
    so the forwarder's invoice can be checked against them (day 9)."""
    c = repo.get_container(db, container_id)
    reached = repo.track(db, container_id).reached()

    def day(m):
        r = reached.get(m)
        return local_day(r.at) if r and r.at else None

    ft = free_time.free_time(discharged=day(Milestone.DISCHARGED), full_out=day(Milestone.FULL_OUT),
                             empty_in=day(Milestone.EMPTY_IN), demurrage=free_time.EXAMPLE_DEMURRAGE,
                             detention=free_time.EXAMPLE_DETENTION, today=today)
    lfd = c.last_free_day or ft.last_free_day
    end = day(Milestone.FULL_OUT) or today
    if c.last_free_day and end:
        # the terminal's own last free day wins over the one computed from the tariff
        dem_days = max(0, (end - c.last_free_day).days)
        ft = free_time.FreeTime(c.last_free_day, dem_days, free_time.EXAMPLE_DEMURRAGE.charge(dem_days),
                                ft.detention_free_until, ft.detention_days, ft.detention_minor)
    result = {"shipmentRef": c.shipment_ref, "containerNumber": c.number, "lastFreeDay": lfd.isoformat() if lfd else None,
              "demurrageDays": ft.demurrage_days, "demurrageMinor": ft.demurrage_minor,
              "detentionDays": ft.detention_days, "detentionMinor": ft.detention_minor, "currency": "USD"}
    if ft.demurrage_days:
        repo.raise_flag(db, key=f"demurrage:{container_id}", shipment_ref=c.shipment_ref, container_id=container_id,
                        code="demurrage_incurred",
                        message=f"{c.number} left the terminal {ft.demurrage_days} days after its last free day "
                                f"({lfd}). Expect about ${ft.demurrage_minor / 100:,.2f} demurrage on the invoice.",
                        evidence=result)
    if ft.detention_days:
        repo.raise_flag(db, key=f"detention:{container_id}", shipment_ref=c.shipment_ref, container_id=container_id,
                        code="detention_incurred",
                        message=f"{c.number} came back empty {ft.detention_days} days after free time ended. "
                                f"Expect about ${ft.detention_minor / 100:,.2f} detention.",
                        evidence=result)
    return result


def reached_output(db: Executor, container_id: int, milestone: Milestone) -> dict:
    c = repo.get_container(db, container_id)
    r = repo.track(db, container_id).reached().get(milestone)
    return {"shipmentRef": c.shipment_ref, "containerNumber": c.number, "milestone": milestone.value,
            "at": r.at.astimezone(timezone.utc).isoformat() if r and r.at else None,
            "implied": bool(r and r.implied)}
