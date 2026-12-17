"""Day 21: SLAs count New York business hours, and the offset rule matches the tz database."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from truemargin.exceptions import aging

NY = ZoneInfo("America/New_York")
UTC = timezone.utc


def ny(*args) -> datetime:
    return datetime(*args, tzinfo=NY).astimezone(UTC)


instants = st.datetimes(min_value=datetime(2024, 1, 1), max_value=datetime(2032, 12, 31)).map(
    lambda d: d.replace(microsecond=0, tzinfo=UTC))


@settings(max_examples=2000)
@given(instants)
def test_offset_matches_zoneinfo(at):
    assert aging.utc_offset(at) == at.astimezone(NY).utcoffset()


def test_offset_switches_at_the_right_instant_in_2026():
    # DST starts Mar 8 2026 at 2:00 EST (7:00 UTC), ends Nov 1 2026 at 2:00 EDT (6:00 UTC)
    assert aging.utc_offset(datetime(2026, 3, 8, 6, 59, tzinfo=UTC)) == timedelta(hours=-5)
    assert aging.utc_offset(datetime(2026, 3, 8, 7, 0, tzinfo=UTC)) == timedelta(hours=-4)
    assert aging.utc_offset(datetime(2026, 11, 1, 5, 59, tzinfo=UTC)) == timedelta(hours=-4)
    assert aging.utc_offset(datetime(2026, 11, 1, 6, 0, tzinfo=UTC)) == timedelta(hours=-5)


def test_friday_afternoon_to_monday_morning_is_one_business_hour():
    assert aging.business_seconds(ny(2026, 10, 9, 16, 30), ny(2026, 10, 12, 9, 30)) == 3600


def test_nights_and_weekends_do_not_count():
    assert aging.business_seconds(ny(2026, 10, 10, 9), ny(2026, 10, 11, 17)) == 0     # Saturday to Sunday
    assert aging.business_seconds(ny(2026, 10, 7, 18), ny(2026, 10, 8, 8)) == 0       # overnight
    assert aging.business_seconds(ny(2026, 10, 7, 9), ny(2026, 10, 7, 17)) == 8 * 3600


def test_a_week_across_the_clock_change_is_forty_hours():
    assert aging.business_seconds(ny(2026, 10, 30, 9), ny(2026, 11, 6, 9)) == 40 * 3600


def test_an_sla_raised_late_on_friday_falls_due_on_monday():
    due = aging.due_at(ny(2026, 10, 9, 16), 4)
    assert due.astimezone(NY).replace(tzinfo=None) == datetime(2026, 10, 12, 12, 0)


def test_raised_at_night_the_clock_starts_at_nine():
    due = aging.due_at(ny(2026, 10, 7, 23, 15), 8)
    assert due.astimezone(NY).replace(tzinfo=None) == datetime(2026, 10, 8, 17, 0)


@settings(max_examples=300)
@given(instants, st.integers(min_value=1, max_value=80 * 3600))
def test_adding_business_time_and_measuring_it_agree(start, seconds):
    end = aging.add_business_seconds(start, seconds)
    assert aging.business_seconds(start, end) == seconds
    local = end.astimezone(NY)
    assert local.weekday() < 5 and (9, 0) <= (local.hour, local.minute) <= (17, 0)


@settings(max_examples=300)
@given(instants, instants, instants)
def test_business_time_adds_up_over_consecutive_spans(a, b, c):
    a, b, c = sorted((a, b, c))
    assert aging.business_seconds(a, c) == aging.business_seconds(a, b) + aging.business_seconds(b, c)


def test_strings_from_either_database_backend_parse_to_the_same_instant():
    assert aging.as_utc("2026-10-07 14:00:00") == aging.as_utc("2026-10-07 14:00:00+00:00") \
        == datetime(2026, 10, 7, 14, tzinfo=UTC)


def test_buckets_and_labels():
    assert aging.bucket(7 * 3600) == "under_1_day"
    assert aging.bucket(8 * 3600) == "1_to_3_days"
    assert aging.bucket(60 * 3600) == "over_7_days"
    assert aging.describe(17 * 3600) == "2d 1h"
    assert aging.describe(16 * 3600) == "2d"
    assert aging.describe(1800) == "30m"
