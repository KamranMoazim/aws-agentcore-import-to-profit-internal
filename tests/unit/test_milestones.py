"""A container's state comes from every event received, not from the last one."""
from datetime import datetime, timedelta, timezone

from truemargin.logistics.milestones import Event, Milestone, Track, from_event_name, shipment_state

T0 = datetime(2026, 11, 3, 14, 20, tzinfo=timezone(timedelta(hours=8)))


def ev(code, days=0, eid=None, **kw):
    return Event("terminal49", eid or code, code, T0 + timedelta(days=days), **kw)


def test_event_names_map_to_milestones_and_side_events_dont_move_anything():
    assert from_event_name("container.transport.vessel_loaded") == (Milestone.LOADED, "vessel_loaded")
    assert from_event_name("container.transport.transshipment_arrived") == (None, "transshipment_arrived")
    t = Track()
    t.add(ev("transshipment_arrived", 4))
    assert t.state == Milestone.BOOKED and [e.code for e in t.side_events()] == ["transshipment_arrived"]


def test_a_duplicate_is_kept_once():
    t = Track()
    assert t.add(ev("vessel_departed", 1)) == "new"
    assert t.add(ev("vessel_departed", 1)) == "duplicate"
    assert len(t.events) == 1


def test_a_later_milestone_implies_the_earlier_ones():
    t = Track()
    t.add(ev("vessel_discharged", 31))
    r = t.reached()
    assert t.state == Milestone.DISCHARGED
    assert r[Milestone.ARRIVED].implied and r[Milestone.ARRIVED].at is None
    assert not r[Milestone.DISCHARGED].implied
    assert t.has_reached(Milestone.LOADED)


def test_out_of_order_events_end_in_the_same_state_and_are_listed():
    t = Track()
    t.add(ev("vessel_discharged", 31))
    t.add(ev("vessel_arrived", 30))
    assert t.state == Milestone.DISCHARGED
    assert not t.reached()[Milestone.ARRIVED].implied
    assert [e.code for e in t.out_of_order()] == ["vessel_arrived"]


def test_an_invalidated_event_stops_counting():
    t = Track()
    t.add(ev("vessel_loaded"))
    t.add(ev("vessel_departed", 1))
    assert t.add(ev("vessel_departed", 1, invalidated=True)) == "invalidates"
    assert t.state == Milestone.LOADED


def test_the_milestone_time_is_the_earliest_valid_event():
    t = Track()
    t.add(ev("vessel_loaded", 0, eid="a"))
    t.add(Event("manual", "m1", "vessel_loaded", T0 + timedelta(hours=5)))
    assert t.reached()[Milestone.LOADED].at == T0


def test_a_shipment_is_as_far_along_as_its_slowest_container():
    a, b = Track(), Track()
    a.add(ev("full_out", 37))
    b.add(ev("vessel_discharged", 31))
    assert shipment_state([a, b]) == Milestone.DISCHARGED
    assert shipment_state([]) == Milestone.BOOKED
