"""Terminal49 resources into TrueMargin's own shapes.

A transport event becomes ``milestones.Event``. Its id is Terminal49's transport event id, so a
webhook and a poll that both deliver the same event collapse into one row. ETA changes and
last-free-day changes are not milestones; they come out as ``EtaChange`` and ``LfdChange``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from integrations.terminal49.webhooks import Notification
from truemargin.logistics.milestones import Event

SOURCE = "terminal49"
_PREFIX = "container.transport."


@dataclass(frozen=True)
class EtaChange:
    bill_of_lading: str | None
    eta: datetime
    original_eta: datetime | None
    at: datetime
    source_event_id: str


@dataclass(frozen=True)
class LfdChange:
    container_number: str
    last_free_day: date | None
    source_event_id: str


def ts(v: str | None) -> datetime | None:
    if not v:
        return None
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def _by_id(included: list[dict]) -> dict[tuple[str, str], dict]:
    return {(r.get("type"), r.get("id")): r for r in included}


def event_code(name: str) -> str:
    return name[len(_PREFIX):] if name.startswith(_PREFIX) else name


def transport_event(resource: dict, included: list[dict] | None = None) -> tuple[str | None, Event]:
    """(container number, Event) for one ``transport_event`` resource."""
    idx = _by_id(included if included is not None else resource.get("_included", []))
    a = resource.get("attributes", {})
    rel = resource.get("relationships") or {}

    def related(name):
        ref = (rel.get(name) or {}).get("data") or {}
        return idx.get((ref.get("type"), ref.get("id")))

    container = related("container")
    vessel = related("vessel")
    location = related("location")
    locode = a.get("location_locode") or ((location or {}).get("attributes") or {}).get("locode")
    ev = Event(
        source=SOURCE, event_id=resource["id"], code=event_code(a.get("event", "")),
        occurred_at=ts(a.get("timestamp")) or ts(a.get("created_at")),
        locode=locode, vessel=((vessel or {}).get("attributes") or {}).get("name"),
        voyage=a.get("voyage_number"), invalidated=bool(a.get("invalidated_at")))
    number = ((container or {}).get("attributes") or {}).get("number")
    return number, ev


def from_notification(n: Notification) -> dict:
    """Everything useful in one webhook: {'events': [(container, Event)], 'etas': [...], 'lfds': [...]}."""
    out: dict = {"events": [], "etas": [], "lfds": [], "tracking_request": None}
    if n.event.startswith(_PREFIX) and "estimated" not in n.event:
        for te in n.all("transport_event"):
            out["events"].append(transport_event(te, n.included))
    elif n.event in ("shipment.estimated.arrival", "container.transport.estimated.vessel_arrived"):
        for s in n.all("shipment"):
            a = s.get("attributes", {})
            eta = ts(a.get("pod_eta_at"))
            if eta:
                out["etas"].append(EtaChange(a.get("bill_of_lading_number"), eta, ts(a.get("pod_original_eta_at")),
                                             ts(n.created_at), n.id))
    elif n.event == "container.pickup_lfd.changed":
        for c in n.all("container"):
            a = c.get("attributes", {})
            lfd = a.get("pickup_lfd")
            out["lfds"].append(LfdChange(a.get("number"), date.fromisoformat(lfd[:10]) if lfd else None, n.id))
    elif n.event.startswith("tracking_request."):
        out["tracking_request"] = n.find("tracking_request")
    return out
