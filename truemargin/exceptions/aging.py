"""Day 21: business-hour SLAs and aging.

An exception raised at 16:30 on a Friday is not 64 hours late on Monday morning. SLAs count
business hours: 9:00 to 17:00 in New York, Monday to Friday. The office calendar is the one the
AP team keeps; public holidays are not modelled yet (a holiday makes an item look one day older
than it is, which errs on the side of looking at it).

The New York offset is computed here from the US rule (daylight time from 2:00 on the second
Sunday of March to 2:00 on the first Sunday of November) instead of from the tz database, so the
Lambda needs no tzdata package. The tests check it against zoneinfo for every hour across years.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

OPEN = time(9, 0)
CLOSE = time(17, 0)
DAY_S = 8 * 3600
UTC = timezone.utc

BUCKETS = (("under_1_day", 8), ("1_to_3_days", 24), ("3_to_7_days", 56), ("over_7_days", None))


def _nth_sunday(year: int, month: int, n: int) -> date:
    d = date(year, month, 1)
    first = d + timedelta(days=(6 - d.weekday()) % 7)
    return first + timedelta(weeks=n - 1)


def utc_offset(at_utc: datetime) -> timedelta:
    """New York's offset from UTC at an instant: -4h in daylight time, -5h otherwise."""
    at_utc = as_utc(at_utc)
    y = at_utc.year
    starts = datetime.combine(_nth_sunday(y, 3, 2), time(7, 0), UTC)    # 2:00 EST = 7:00 UTC
    ends = datetime.combine(_nth_sunday(y, 11, 1), time(6, 0), UTC)     # 2:00 EDT = 6:00 UTC
    return timedelta(hours=-4) if starts <= at_utc < ends else timedelta(hours=-5)


def as_utc(dt: datetime | str) -> datetime:
    """Accept a datetime or the string either database backend returns; naive means UTC."""
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def to_local(at_utc: datetime) -> datetime:
    """UTC instant -> naive New York wall-clock time."""
    at_utc = as_utc(at_utc)
    return (at_utc + utc_offset(at_utc)).replace(tzinfo=None)


def to_utc(local: datetime) -> datetime:
    """Naive New York wall-clock time -> UTC. Only used for 9:00 and 17:00, which DST never skips."""
    guess = local.replace(tzinfo=UTC) + timedelta(hours=5)
    off = utc_offset(guess)
    return local.replace(tzinfo=UTC) - off


def _is_workday(d: date) -> bool:
    return d.weekday() < 5


def business_seconds(start: datetime, end: datetime) -> int:
    """Business seconds between two instants (0 if end is before start)."""
    start, end = as_utc(start), as_utc(end)
    if end <= start:
        return 0
    total = timedelta(0)
    day = to_local(start).date()
    last = to_local(end).date()
    while day <= last:
        if _is_workday(day):
            a = max(start, to_utc(datetime.combine(day, OPEN)))
            b = min(end, to_utc(datetime.combine(day, CLOSE)))
            if b > a:
                total += b - a
        day += timedelta(days=1)
    return int(total.total_seconds())


def add_business_seconds(start: datetime, seconds: int) -> datetime:
    """The instant `seconds` business seconds after `start`."""
    start = as_utc(start)
    if seconds <= 0:
        return start
    day = to_local(start).date()
    left = seconds
    while True:
        if _is_workday(day):
            opens = to_utc(datetime.combine(day, OPEN))
            closes = to_utc(datetime.combine(day, CLOSE))
            a = max(start, opens)
            if a < closes:
                room = int((closes - a).total_seconds())
                if left <= room:
                    return a + timedelta(seconds=left)
                left -= room
        day += timedelta(days=1)


def due_at(raised_at: datetime, sla_hours: int) -> datetime:
    return add_business_seconds(raised_at, sla_hours * 3600)


def bucket(age_s: int) -> str:
    for name, limit_h in BUCKETS:
        if limit_h is None or age_s < limit_h * 3600:
            return name
    return BUCKETS[-1][0]


def describe(age_s: int) -> str:
    """'3h', '2d 4h' in business time (a business day is 8 hours)."""
    hours = age_s // 3600
    days, hours = divmod(hours, 8)
    if days and hours:
        return f"{days}d {hours}h"
    if days:
        return f"{days}d"
    return f"{hours}h" if hours else f"{age_s // 60}m"
