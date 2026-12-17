"""Which bill of lading a tracker can follow, and what the free time costs."""
from datetime import date, datetime, timezone

import pytest

from truemargin.logistics import bills_of_lading as bl
from truemargin.logistics import free_time as ft


def test_the_master_bill_is_tracked_with_the_carriers_scac():
    r = bl.tracking_request(mbl="ONEY SZXF 07316500", hbl="BWFNYC2611087", carrier_scac="oney")
    assert (r.request_type, r.request_number, r.scac, r.warnings) == ("bill_of_lading", "ONEYSZXF07316500",
                                                                     "ONEY", ())


def test_a_house_bill_alone_is_never_sent():
    with pytest.raises(bl.Invalid, match="master B/L"):
        bl.tracking_request(mbl=None, hbl="BWFNYC2611087", carrier_scac="ONEY")


def test_the_house_bill_pasted_as_master_is_caught_by_the_forwarders_prefix():
    with pytest.raises(bl.Invalid, match="house B/L"):
        bl.tracking_request(mbl="BWFNYC2611087", hbl=None, carrier_scac="ONEY", forwarder_prefixes=("BWF",))


def test_same_number_twice_is_refused_and_odd_prefix_warns():
    with pytest.raises(bl.Invalid, match="same"):
        bl.tracking_request(mbl="ONEYSZXF07316500", hbl="ONEYSZXF07316500", carrier_scac="ONEY")
    r = bl.tracking_request(mbl="SZXF07316500", hbl=None, carrier_scac="ONEY")
    assert r.warnings and "start with ONEY" in r.warnings[0]
    with pytest.raises(bl.Invalid):
        bl.scac("O1")


def test_last_free_day_and_demurrage_for_shp_1042():
    # Discharged in Newark Dec 4, four free days, trucked out Dec 10, empty back Dec 16.
    r = ft.free_time(discharged=date(2026, 12, 4), full_out=date(2026, 12, 10), empty_in=date(2026, 12, 16),
                     demurrage=ft.EXAMPLE_DEMURRAGE, detention=ft.EXAMPLE_DETENTION)
    assert r.last_free_day == date(2026, 12, 8)
    assert (r.demurrage_days, r.demurrage_minor) == (2, 30_000)
    assert r.detention_free_until == date(2026, 12, 14)
    assert (r.detention_days, r.detention_minor) == (2, 25_000)
    assert r.total_minor == 55_000


def test_tiers_get_dearer_and_the_clock_runs_to_today():
    assert ft.EXAMPLE_DEMURRAGE.charge(6) == 4 * 15_000 + 2 * 30_000
    r = ft.free_time(discharged=date(2026, 12, 4), full_out=None, empty_in=None, demurrage=ft.EXAMPLE_DEMURRAGE,
                     detention=ft.EXAMPLE_DETENTION, today=date(2026, 12, 9))
    assert r.demurrage_days == 1 and r.detention_days == 0


def test_isf_is_due_24_hours_before_loading():
    loaded = datetime(2026, 11, 3, 6, 20, tzinfo=timezone.utc)
    assert ft.isf_status(filed_at=datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc), loaded_at=loaded) == "on_time"
    assert ft.isf_status(filed_at=datetime(2026, 11, 2, 7, 0, tzinfo=timezone.utc), loaded_at=loaded) == "late"
    assert ft.isf_status(filed_at=None, loaded_at=loaded) == "missing"
    assert ft.isf_status(filed_at=None, loaded_at=None) == "due"
