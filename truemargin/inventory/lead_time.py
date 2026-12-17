"""Lead time as the containers measured it, not as the factory quoted it (day 15). Pure Python.

A factory quotes production: "45 days after deposit". What a reorder has to cover is everything
from the day the buyer decides to the day the units can be sold:

    ordered ──production──> on board ──on the water──> discharged ──port──> out of the terminal
            ──truck and put-away──> received at the warehouse

The deposit is paid days after the PO, the booking waits for a sailing, the ship calls at other
ports, the terminal is busy, customs holds the box, the 3PL receives it in passes. So the measured
lead time is the PO date to the date the last units were received, and its legs come from the
container milestones (day 6) where they exist. Legs are kept only when their dates run in order
and end by the receipt: a milestone dated after the units were already on the shelf is wrong for
this shipment, so it explains nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

LEGS = ("production", "ocean", "port", "warehouse")
LEG_NAMES = {"production": "order to on board", "ocean": "on the water", "port": "port and customs",
             "warehouse": "truck and put-away"}


@dataclass(frozen=True)
class Observation:
    po_number: str
    supplier_code: str
    ordered_on: date
    received_on: date
    loaded_on: date | None = None
    discharged_on: date | None = None
    out_on: date | None = None
    mode: str = "FCL"
    source: str = "truemargin"          # truemargin: measured from our tables; backfill: the old spreadsheet
    note: str = ""

    def __post_init__(self):
        if self.received_on < self.ordered_on:
            raise ValueError(f"{self.po_number}: received {self.received_on} before it was ordered {self.ordered_on}")

    @property
    def total_days(self) -> int:
        return (self.received_on - self.ordered_on).days

    @property
    def legs_problem(self) -> str | None:
        stops = (self.loaded_on, self.discharged_on, self.out_on)
        if all(s is None for s in stops):
            return "no milestones"
        if any(s is None for s in stops):
            return "milestones missing"
        chain = (self.ordered_on, *stops, self.received_on)
        if any(b < a for a, b in zip(chain, chain[1:])):
            return "milestone dates disagree with the order and receipt dates"
        return None

    @property
    def legs(self) -> dict[str, int] | None:
        if self.legs_problem:
            return None
        return {"production": (self.loaded_on - self.ordered_on).days,
                "ocean": (self.discharged_on - self.loaded_on).days,
                "port": (self.out_on - self.discharged_on).days,
                "warehouse": (self.received_on - self.out_on).days}

    def as_json(self) -> dict:
        return {"poNumber": self.po_number, "supplierCode": self.supplier_code, "mode": self.mode,
                "orderedOn": self.ordered_on.isoformat(), "receivedOn": self.received_on.isoformat(),
                "totalDays": self.total_days, "legs": self.legs, "legsProblem": self.legs_problem,
                "source": self.source, "note": self.note}


@dataclass(frozen=True)
class Stats:
    n: int
    mean: Decimal        # days
    sd: Decimal          # sample standard deviation, days (0 with fewer than two)
    low: int
    high: int

    def as_json(self) -> dict:
        return {"n": self.n, "mean": str(self.mean.quantize(Decimal("0.1"), ROUND_HALF_EVEN)),
                "sd": str(self.sd.quantize(Decimal("0.1"), ROUND_HALF_EVEN)), "min": self.low, "max": self.high}


def stats(values: list[int]) -> Stats:
    if not values:
        raise ValueError("no observations")
    n = len(values)
    mean = Decimal(sum(values)) / n
    var = sum((Decimal(v) - mean) ** 2 for v in values) / (n - 1) if n > 1 else Decimal(0)
    return Stats(n, mean, var.sqrt(), min(values), max(values))


def summary(observations: list[Observation], quoted_days: int) -> dict:
    """Measured total and legs against the quote, for one supplier (and mode)."""
    if not observations:
        raise ValueError("no lead time history")
    total = stats([o.total_days for o in observations])
    with_legs = [o.legs for o in observations if o.legs]
    legs = {k: stats([leg[k] for leg in with_legs]).as_json() for k in LEGS} if with_legs else {}
    later = sum(1 for o in observations if o.total_days > quoted_days)
    return {"measured": total.as_json(), "quotedDays": quoted_days,
            "gapDays": str((total.mean - quoted_days).quantize(Decimal("0.1"), ROUND_HALF_EVEN)),
            "laterThanQuoted": f"{later} of {total.n}", "legs": legs, "legsFrom": len(with_legs),
            "observations": [o.as_json() for o in sorted(observations, key=lambda o: o.ordered_on)]}
