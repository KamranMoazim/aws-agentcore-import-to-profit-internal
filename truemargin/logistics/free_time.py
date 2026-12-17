"""Free time, demurrage and detention, and the ISF deadline. A light model, for warnings.

At the port of discharge the terminal and the carrier give a few **free days**. After that:

* **Demurrage**: the full box is still in the terminal. Counted from discharge (some terminals
  from availability) to the day it's trucked out full. The last day you can take it out without
  paying is the **last free day** (LFD).
* **Detention** (per diem): the carrier's box is outside the terminal. Counted from the day it
  leaves full to the day it comes back empty.

Rates go up the longer it lasts, in tiers, and they're per container per calendar day. A
customs hold or an exam doesn't stop the clock. That's why a slow entry or a warehouse that
can't take the box this week costs real money, and why the LFD belongs next to every arrival.

The US Federal Maritime Commission's 2024 billing rule says what a demurrage or detention
invoice must show and how fast it must be sent; the rates themselves are the carrier's and the
terminal's tariffs. Everything here is illustrative: use the LFD the terminal publishes.

**ISF (10+2)**: for ocean cargo to the US, the importer's ISF must reach CBP at least 24 hours
before the cargo is loaded on the vessel at the foreign port. Late, wrong or missing filings can
draw liquidated damages of up to $5,000 per violation. The broker files it; the shipment record
keeps when.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

ISF_LEAD = timedelta(hours=24)


@dataclass(frozen=True)
class Tier:
    up_to_day: int | None       # last chargeable day of this tier (1-based), None for the rest
    per_day_minor: int


@dataclass(frozen=True)
class Tariff:
    free_days: int
    tiers: tuple[Tier, ...]

    def charge(self, days: int) -> int:
        total, counted = 0, 0
        for t in self.tiers:
            limit = days if t.up_to_day is None else min(days, t.up_to_day)
            if limit > counted:
                total += (limit - counted) * t.per_day_minor
                counted = limit
        return total


@dataclass(frozen=True)
class FreeTime:
    last_free_day: date | None
    demurrage_days: int
    demurrage_minor: int
    detention_free_until: date | None
    detention_days: int
    detention_minor: int

    @property
    def total_minor(self) -> int:
        return self.demurrage_minor + self.detention_minor


# Illustrative tariffs for the running example, per 40' container per calendar day, in US cents.
# Real ones come from the carrier's and the terminal's published tariffs.
EXAMPLE_DEMURRAGE = Tariff(free_days=4, tiers=(Tier(4, 15_000), Tier(None, 30_000)))
EXAMPLE_DETENTION = Tariff(free_days=4, tiers=(Tier(4, 12_500), Tier(None, 20_000)))


def last_free_day(discharged: date, free_days: int) -> date:
    """Free days count from the day after discharge. Discharged 9 Dec with 4 free days: LFD 13 Dec."""
    return discharged + timedelta(days=free_days)


def free_time(*, discharged: date | None, full_out: date | None, empty_in: date | None,
              demurrage: Tariff, detention: Tariff, today: date | None = None) -> FreeTime:
    """Demurrage and detention days and charges so far (to ``today`` while the clock still runs)."""
    lfd = last_free_day(discharged, demurrage.free_days) if discharged else None
    dem_days = 0
    if lfd:
        end = full_out or today
        dem_days = max(0, (end - lfd).days) if end else 0
    det_until = full_out + timedelta(days=detention.free_days) if full_out else None
    det_days = 0
    if det_until:
        end = empty_in or today
        det_days = max(0, (end - det_until).days) if end else 0
    return FreeTime(lfd, dem_days, demurrage.charge(dem_days), det_until, det_days, detention.charge(det_days))


def isf_status(*, filed_at: datetime | None, loaded_at: datetime | None, now: datetime | None = None) -> str:
    """'on_time', 'late', 'missing' (loaded and never filed), 'due' (not loaded yet, not filed)."""
    if filed_at and loaded_at:
        return "on_time" if filed_at <= loaded_at - ISF_LEAD else "late"
    if filed_at:
        return "on_time"
    if loaded_at:
        return "missing"
    return "due"
