"""Day 7: the rules that decide a shipment is late. No model, no database."""
from datetime import date, datetime, timedelta, timezone

import pytest

from truemargin.logistics import delays
from truemargin.logistics.delays import Delay, assess, local_date, severity_for, worse

D = date.fromisoformat


def shp_1042(**over):
    """SHP-1042 as the day 6 fixtures tell it: booked to sail Oct 28, gated in Oct 29, sailed
    Nov 4 via Busan, ETA Newark Nov 28 then Dec 3."""
    args = dict(shipment_ref="SHP-1042", etas=[D("2026-11-28"), D("2026-11-30"), D("2026-12-03")],
                booked_etd=D("2026-10-28"), booked_vessel="MERIDIAN HARMONY", loaded_vessel="MERIDIAN HARMONY",
                departed_on=D("2026-11-04"), full_in_on=D("2026-10-29"), transshipment_ports=("KRPUS",))
    args.update(over)
    return assess(**args)


def test_shp_1042_is_late_by_five_days_with_every_reason():
    d = shp_1042()
    assert (d.original_eta, d.current_eta, d.slip_days, d.severity) == (D("2026-11-28"), D("2026-12-03"), 5, "late")
    assert [r.code for r in d.reasons] == ["eta_slipped", "rolled", "missed_cutoff", "transshipment"]
    assert d.is_delayed and d.key == "delay:SHP-1042:late:2026-12-03"
    assert "2 changes" in d.reasons[0].message


@pytest.mark.parametrize("slip,severity", [(0, "none"), (1, "watch"), (2, "watch"), (3, "late"), (6, "late"),
                                           (7, "severe"), (30, "severe")])
def test_severity_bands(slip, severity):
    assert severity_for(slip) == severity
    d = assess(shipment_ref="S", etas=[D("2026-11-28"), D("2026-11-28") + timedelta(days=slip)])
    assert d.severity == severity and d.is_delayed == (severity in ("late", "severe"))


def test_an_earlier_eta_is_not_a_delay():
    d = assess(shipment_ref="S", etas=[D("2026-11-28"), D("2026-11-25")])
    assert d.slip_days == -3 and d.severity == "none" and [r.code for r in d.reasons] == ["eta_earlier"]


def test_slip_is_first_eta_to_last_not_the_biggest_jump():
    d = assess(shipment_ref="S", etas=[D("2026-11-28"), D("2026-12-08"), D("2026-11-30")])
    assert d.slip_days == 2 and d.severity == "watch"


def test_rolled_by_vessel_name_or_by_sailing_date():
    by_name = shp_1042(loaded_vessel="  meridian   GRACE ", departed_on=D("2026-10-28"))
    assert "rolled" in [r.code for r in by_name.reasons] and "MERIDIAN GRACE" in by_name.reasons[1].message.upper()
    same_name_spacing = shp_1042(loaded_vessel="meridian  harmony", departed_on=D("2026-10-29"))
    assert "rolled" not in [r.code for r in same_name_spacing.reasons]      # a day late is not a roll


def test_rolled_with_no_eta_change_yet_is_watch():
    d = assess(shipment_ref="S", etas=[D("2026-11-28")], booked_etd=D("2026-10-28"), departed_on=D("2026-11-04"))
    assert d.severity == "watch" and not d.is_delayed


def test_missed_cutoff_needs_full_in_on_or_after_the_sailing():
    assert "missed_cutoff" not in [r.code for r in shp_1042(full_in_on=D("2026-10-27")).reasons]
    assert "missed_cutoff" in [r.code for r in shp_1042(full_in_on=D("2026-10-28")).reasons]


def test_transshipment_ports_listed_once_in_order():
    d = shp_1042(transshipment_ports=("KRPUS", "SGSIN", "KRPUS"))
    assert d.reasons[-1].evidence == {"ports": ["KRPUS", "SGSIN"]}


def test_no_eta_at_all():
    d = assess(shipment_ref="S", etas=[])
    assert (d.original_eta, d.current_eta, d.slip_days, d.severity) == (None, None, 0, "none")


def test_the_day_at_the_port_not_in_utc():
    # 22:00 in Newark on Dec 3 is already Dec 4 in UTC
    ts = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
    assert local_date(ts, -300) == D("2026-12-03")
    assert local_date(ts, None) == D("2026-12-04")
    assert local_date(datetime(2026, 12, 4, 3, 0), -300) == D("2026-12-03")    # naive means UTC
    assert local_date(None, 0) is None


def mk(severity, eta, slip=5):
    return Delay("S", D("2026-11-28"), D(eta), slip, severity, ())


@pytest.mark.parametrize("before,after,news", [
    (None, mk("late", "2026-12-03"), True),                                   # first time late
    (None, mk("watch", "2026-11-30", 2), False),                              # watching is not news
    (mk("late", "2026-12-03"), mk("late", "2026-12-03"), False),              # the same again
    (mk("late", "2026-12-03"), mk("late", "2026-12-04", 6), False),           # one more day: not news
    (mk("late", "2026-12-03"), mk("late", "2026-12-06", 8), True),            # three more days
    (mk("late", "2026-12-03"), mk("severe", "2026-12-05", 7), True),          # worse band
    (mk("severe", "2026-12-08", 10), mk("late", "2026-12-03"), False),        # better is not news
])
def test_what_counts_as_news(before, after, news):
    assert worse(before, after) is news


def test_constants_are_ordered():
    assert delays.WATCH_DAYS < delays.LATE_DAYS < delays.SEVERE_DAYS
