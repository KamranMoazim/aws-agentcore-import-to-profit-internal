"""Is this shipment late? Deterministic rules over what the carrier published.

The rules decide whether there is a delay and how bad it is. Nothing downstream (the impact
agent included) can change that answer: the agent only explains who it hurts.

Inputs are dates as the port sees them (local days), because "arrives on the 3rd" means the 3rd
in Newark. A slip is counted against the first ETA the carrier published after booking.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

# Slip, in days, against the first ETA. Under WATCH nobody needs to hear about it.
WATCH_DAYS = 1
LATE_DAYS = 3
SEVERE_DAYS = 7
# A departure this many days after the booked ETD means the box missed its sailing.
ROLLED_AFTER_DAYS = 2

SEVERITIES = ("none", "watch", "late", "severe")


@dataclass(frozen=True)
class Reason:
    code: str          # eta_slipped, rolled, transshipment, missed_cutoff
    message: str
    evidence: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Delay:
    shipment_ref: str
    original_eta: date | None
    current_eta: date | None
    slip_days: int
    severity: str
    reasons: tuple[Reason, ...]

    @property
    def is_delayed(self) -> bool:
        """The one answer the rest of the system acts on."""
        return self.severity in ("late", "severe")

    @property
    def key(self) -> str:
        """One assessment per shipment, severity and arrival date: a further slip is news,
        the same ETA published again is not."""
        return f"delay:{self.shipment_ref}:{self.severity}:{self.current_eta}"

    def as_dict(self) -> dict:
        return {"shipmentRef": self.shipment_ref,
                "originalEta": self.original_eta.isoformat() if self.original_eta else None,
                "currentEta": self.current_eta.isoformat() if self.current_eta else None,
                "slipDays": self.slip_days, "severity": self.severity, "delayed": self.is_delayed,
                "reasons": [{"code": r.code, "message": r.message, "evidence": r.evidence} for r in self.reasons]}


def local_date(ts: datetime | None, offset_min: int | None) -> date | None:
    """The day at the port. Naive timestamps are taken as UTC."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if offset_min is None:
        return ts.date()
    return ts.astimezone(timezone(timedelta(minutes=offset_min))).date()


def severity_for(slip_days: int) -> str:
    if slip_days >= SEVERE_DAYS:
        return "severe"
    if slip_days >= LATE_DAYS:
        return "late"
    if slip_days >= WATCH_DAYS:
        return "watch"
    return "none"


def assess(*, shipment_ref: str, etas: list[date], booked_etd: date | None = None,
           booked_vessel: str | None = None, loaded_vessel: str | None = None,
           departed_on: date | None = None, full_in_on: date | None = None,
           transshipment_ports: tuple[str, ...] = ()) -> Delay:
    """`etas` in the order the carrier published them, first one first."""
    original = etas[0] if etas else None
    current = etas[-1] if etas else None
    slip = (current - original).days if original and current else 0
    reasons: list[Reason] = []
    if slip > 0:
        reasons.append(Reason("eta_slipped",
                              f"ETA moved from {original} to {current}: {slip} day{'s' if slip != 1 else ''} later, "
                              f"over {len(etas) - 1} change{'s' if len(etas) != 2 else ''}",
                              {"etas": [d.isoformat() for d in etas]}))
    elif slip < 0:
        reasons.append(Reason("eta_earlier", f"ETA moved earlier, from {original} to {current}",
                              {"etas": [d.isoformat() for d in etas]}))
    rolled = False
    if booked_vessel and loaded_vessel and _vessel(booked_vessel) != _vessel(loaded_vessel):
        rolled = True
        booked, loaded = _vessel(booked_vessel), _vessel(loaded_vessel)
        reasons.append(Reason("rolled", f"Booked on {booked}, loaded on {loaded}: the box was rolled",
                              {"booked": booked, "loaded": loaded}))
    elif booked_etd and departed_on and (departed_on - booked_etd).days >= ROLLED_AFTER_DAYS:
        rolled = True
        reasons.append(Reason("rolled", f"Booked to sail {booked_etd}, sailed {departed_on}: "
                                        f"{(departed_on - booked_etd).days} days after the booking",
                              {"bookedEtd": booked_etd.isoformat(), "departed": departed_on.isoformat()}))
    if booked_etd and full_in_on and full_in_on >= booked_etd:
        reasons.append(Reason("missed_cutoff", f"The full box reached the terminal on {full_in_on}, on or after "
                                               f"the booked sailing ({booked_etd}): it missed the cargo cut-off",
                              {"fullIn": full_in_on.isoformat(), "bookedEtd": booked_etd.isoformat()}))
    if transshipment_ports:
        ports = tuple(dict.fromkeys(transshipment_ports))
        reasons.append(Reason("transshipment", f"Transshipped at {', '.join(ports)}: each change of vessel "
                                               f"can add days", {"ports": list(ports)}))
    severity = severity_for(slip)
    if rolled and severity == "none":
        severity = "watch"           # rolled but no ETA moved yet: the ETA usually follows
    return Delay(shipment_ref, original, current, slip, severity, tuple(reasons))


def _vessel(name: str) -> str:
    return " ".join(name.upper().split())


def worse(a: Delay | None, b: Delay) -> bool:
    """Is `b` news compared with the last assessment `a` that people were told about?"""
    if not b.is_delayed:
        return False
    if a is None or not a.is_delayed:
        return True
    if SEVERITIES.index(b.severity) > SEVERITIES.index(a.severity):
        return True
    return bool(a.current_eta and b.current_eta and (b.current_eta - a.current_eta).days >= LATE_DAYS)
