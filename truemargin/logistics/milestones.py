"""A container's journey as an ordered list of milestones, and how events move it along.

Carriers report what happened to a box as events: loaded, departed, arrived, discharged, out
of the terminal full, back in empty. Tracking services (Terminal49 here) pass them on, but not
neatly: the same event comes twice (a webhook retry, then the same event again from a poll),
events come out of order (the terminal reports the discharge before the carrier reports the
arrival), a carrier corrects itself (an event is invalidated), and some events are optional
(transshipment, rail).

The state of a container is never the last event received. It is the furthest milestone that
any valid event proves, and every earlier milestone is *implied* by it: a box that was
discharged in Newark arrived in Newark, even if the arrival event is still on its way.

Pure functions. Nothing here reads a database or calls AWS.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Milestone(str, Enum):
    """The main line, in order. A container's state is one of these."""
    BOOKED = "booked"                   # the forwarder has space on a sailing
    EMPTY_OUT = "empty_out"             # empty box picked up at origin for stuffing
    FULL_IN = "full_in"                 # stuffed box gated into the origin terminal
    LOADED = "vessel_loaded"            # on board at the port of loading: FOB risk passes here
    DEPARTED = "vessel_departed"
    ARRIVED = "vessel_arrived"          # at the port of discharge
    DISCHARGED = "vessel_discharged"    # off the ship: terminal free time starts counting
    AVAILABLE = "available"             # customs and freight released, terminal will let it go
    FULL_OUT = "full_out"               # trucked out full: demurrage stops, detention starts
    DELIVERED = "delivered"             # at the warehouse
    EMPTY_IN = "empty_in"               # empty box returned: detention stops, journey over

    @property
    def rank(self) -> int:
        return ORDER.index(self)

    @property
    def label(self) -> str:
        return LABELS[self]


ORDER = list(Milestone)

LABELS = {
    Milestone.BOOKED: "Booked",
    Milestone.EMPTY_OUT: "Empty picked up at origin",
    Milestone.FULL_IN: "Full in at origin terminal",
    Milestone.LOADED: "Loaded on board",
    Milestone.DEPARTED: "Departed port of loading",
    Milestone.ARRIVED: "Arrived at port of discharge",
    Milestone.DISCHARGED: "Discharged",
    Milestone.AVAILABLE: "Available for pickup",
    Milestone.FULL_OUT: "Out of terminal, full",
    Milestone.DELIVERED: "Delivered",
    Milestone.EMPTY_IN: "Empty returned",
}

# The milestones a shipment workflow waits for. The others are recorded when they come, but a
# missing one never holds anything up: many carriers never send EMPTY_OUT or DELIVERED.
WAITED = (Milestone.LOADED, Milestone.DEPARTED, Milestone.ARRIVED, Milestone.DISCHARGED,
          Milestone.FULL_OUT, Milestone.EMPTY_IN)

# Events that are recorded but don't move the main line.
SIDE_EVENTS = {
    "transshipment_arrived", "transshipment_discharged", "transshipment_loaded", "transshipment_departed",
    "feeder_arrived", "feeder_discharged", "feeder_loaded", "feeder_departed",
    "vessel_berthed", "not_available",
    "rail_loaded", "rail_departed", "rail_arrived", "rail_unloaded", "arrived_at_inland_destination",
}

_BY_NAME = {m.value: m for m in Milestone}


def from_event_name(name: str) -> tuple[Milestone | None, str]:
    """``container.transport.vessel_loaded`` -> (LOADED, "vessel_loaded"). Side events and
    anything unknown come back with None, so they are kept but never move the state."""
    code = name.removeprefix("container.transport.")
    return _BY_NAME.get(code) if code != "booked" else None, code


@dataclass(frozen=True)
class Event:
    """One event about one container, from whatever source."""
    source: str                 # 'terminal49', 'manual'
    event_id: str               # the source's id: the idempotency key
    code: str                   # vessel_loaded, transshipment_arrived, ...
    occurred_at: datetime       # when it happened (carrier time, with offset)
    locode: str | None = None
    vessel: str | None = None
    voyage: str | None = None
    invalidated: bool = False

    @property
    def milestone(self) -> Milestone | None:
        return _BY_NAME.get(self.code) if self.code != "booked" else None


@dataclass(frozen=True)
class Reached:
    milestone: Milestone
    at: datetime | None          # None when implied by a later milestone
    event_id: str | None
    implied: bool


@dataclass
class Track:
    """What is known about one container, rebuilt from every event ever received."""
    events: list[Event] = field(default_factory=list)

    def add(self, e: Event) -> str:
        """Returns 'new', 'duplicate' or 'invalidates'. Never raises for an odd event: the log
        keeps everything, and the state is recomputed from the log."""
        for i, old in enumerate(self.events):
            if old.source == e.source and old.event_id == e.event_id:
                if e.invalidated and not old.invalidated:
                    self.events[i] = e
                    return "invalidates"
                return "duplicate"
        self.events.append(e)
        return "new"

    def valid(self) -> list[Event]:
        return sorted((e for e in self.events if not e.invalidated), key=lambda e: e.occurred_at)

    def reached(self) -> dict[Milestone, Reached]:
        """Each main-line milestone that is proven, by its own event or implied by a later one.
        The time of a milestone is its earliest valid event (a duplicate from another source
        doesn't move it)."""
        seen: dict[Milestone, Event] = {}
        for e in self.valid():
            m = e.milestone
            if m is not None and m not in seen:
                seen[m] = e
        if not seen:
            return {}
        furthest = max(seen, key=lambda m: m.rank)
        out = {}
        for m in ORDER[1:furthest.rank + 1]:
            e = seen.get(m)
            out[m] = Reached(m, e.occurred_at if e else None, e.event_id if e else None, e is None)
        return out

    @property
    def state(self) -> Milestone:
        r = self.reached()
        return max(r, key=lambda m: m.rank) if r else Milestone.BOOKED

    def has_reached(self, m: Milestone) -> bool:
        return self.state.rank >= m.rank

    def out_of_order(self) -> list[Event]:
        """Events received after an event for a later milestone. Normal, and handled; listed
        so a person reading the log can see why the received order differs from the real one."""
        out, best = [], -1
        for e in self.events:
            m = e.milestone
            if m is None or e.invalidated:
                continue
            if m.rank < best:
                out.append(e)
            best = max(best, m.rank)
        return out

    def side_events(self) -> list[Event]:
        return [e for e in self.valid() if e.milestone is None]


def shipment_state(tracks: list[Track]) -> Milestone:
    """A shipment is as far along as its slowest container."""
    if not tracks:
        return Milestone.BOOKED
    return min((t.state for t in tracks), key=lambda m: m.rank)
