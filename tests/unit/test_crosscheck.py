"""Across documents: invoice against packing list, and the shipment's packing lists against the box."""
import dataclasses

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin import bda, crosscheck, invoices, packing
from truemargin.crosscheck import Booking


def invoice(name="ci_fsly_260918"):
    return invoices.from_extraction(bda.normalize(load_json(f"bda/{name}.result.json"))).invoice


def plist(name="pl_fsly_260918"):
    return packing.from_extraction(bda.normalize(load_json(f"bda/{name}.result.json"))).packing_list


def booking(**kw):
    raw = load_json("example/booking_shp_1042.json")
    base = dict(shipment_ref=raw["shipment_ref"], container_type=raw["container_type"],
                container_count=raw["container_count"], po_numbers=tuple(raw["po_numbers"]),
                booked_packages=raw["booked_packages"], booked_gross_g=4_300_000, booked_volume_cm3=48_000_000)
    return Booking(**{**base, **kw})


def replace_line(pl, idx, **kw):
    lines = list(pl.lines)
    lines[idx] = dataclasses.replace(lines[idx], **kw)
    return dataclasses.replace(pl, lines=tuple(lines))


# ---- invoice against packing list --------------------------------------------------------------

def test_foshan_bills_100_lamps_and_packed_95():
    checks = crosscheck.invoice_vs_packing_list(invoice(), plist())
    assert [c.code for c in checks] == ["invoiced_vs_packed"]
    c = checks[0]
    assert c.severity == "error" and c.path == "line_items[1].quantity"
    assert c.message.startswith("LY-LP-2210: 100 invoiced, 95 packed (19 x 5).")
    assert "quantity column agrees with the invoice; its cartons don't" in c.message


def test_dongguan_invoice_and_packing_list_agree_across_a_part_carton():
    assert crosscheck.invoice_vs_packing_list(invoice("ci_dgbw_bw261107"), plist("pl_dgbw_bw261107")) == []


def test_cartons_agree_but_the_quantity_column_has_a_typo():
    pl = replace_line(plist(), 1, cartons=20, stated_quantity=110)
    assert [(c.code, c.severity) for c in crosscheck.invoice_vs_packing_list(invoice(), pl)] == \
        [("pl_quantity_typo", "warning")]


def test_more_packed_than_invoiced():
    pl = replace_line(plist(), 0, cartons=250, stated_quantity=250)
    (c,) = crosscheck.invoice_vs_packing_list(invoice(), replace_line(pl, 1, cartons=20))
    assert c.code == "invoiced_vs_packed" and "240 invoiced, 250 packed" in c.message


def test_an_invoiced_item_missing_from_the_packing_list():
    pl = dataclasses.replace(plist(), lines=plist().lines[:1])
    assert [c.code for c in crosscheck.invoice_vs_packing_list(invoice(), pl)] == ["not_packed"]


def test_goods_packed_that_the_invoice_does_not_declare():
    pl = replace_line(plist(), 1, item_code="LY-LP-2290", cartons=20)
    codes = sorted(c.code for c in crosscheck.invoice_vs_packing_list(invoice(), pl))
    assert codes == ["not_packed", "packed_not_invoiced"]


@pytest.mark.parametrize("field,value,code", [
    ("invoice_number", "LY-CI-260917", "pl_invoice_differs"),
    ("po_number", "PO-1043", "pl_po_differs"),
    ("seller_name", "Foshan Lianyi Trading Co., Ltd.", "pl_seller_differs"),
])
def test_a_packing_list_for_another_invoice(field, value, code):
    pl = dataclasses.replace(plist(), **{field: value})
    assert code in [c.code for c in crosscheck.invoice_vs_packing_list(invoice(), pl)]


def test_reference_formatting_is_not_a_difference():
    pl = dataclasses.replace(plist(), invoice_number="ly-ci 260918", po_number="PO 1042")
    assert [c.code for c in crosscheck.invoice_vs_packing_list(invoice(), pl)] == ["invoiced_vs_packed"]


# ---- the shipment against the box ------------------------------------------------------------------

def test_running_example_fits_a_40hc_but_not_the_booking():
    r = crosscheck.load_check(booking(), [plist(), plist("pl_dgbw_bw261107")])
    assert (r.packages, r.gross_g, r.volume_cm3) == (292, 4_489_900, 57_017_000)
    assert [(c.code, c.severity) for c in r.checks] == [("booked_packages_differ", "warning"),
                                                       ("booked_volume_differs", "warning")]
    assert "booked 293 packages, packed 292 packages" in r.checks[0].message
    assert "booked 48.000 CBM, packed 57.017 CBM (+18.8%)" in r.checks[1].message
    j = r.as_json()
    assert j["container"] == "1 x 40HC" and j["volumeCbm"] == "57.017" and j["grossKg"] == "4489.9"
    assert j["volumeUsedPct"] == "83.8" and j["vgmEstimateKg"] == "8389.9" and j["smallestThatFits"] == "40GP"
    assert j["waitingFor"] == []


def test_the_load_uses_line_weights_not_the_mistyped_total():
    r = crosscheck.load_check(booking(), [plist(), plist("pl_dgbw_bw261107")])
    assert r.gross_g == 3_850_500 + 639_400


def test_until_every_po_has_a_packing_list_the_booking_is_not_compared():
    r = crosscheck.load_check(booking(), [plist()])
    assert [c.code for c in r.checks] == ["waiting_for_packing_list"]
    assert r.missing_po_numbers == ("PO-1043",)


def test_the_same_cargo_booked_in_a_20_foot_box():
    r = crosscheck.load_check(booking(container_type="20GP"), [plist(), plist("pl_dgbw_bw261107")])
    assert [(c.code, c.severity) for c in r.checks][0] == ("over_container_volume", "error")


def test_just_above_what_loads_well_in_a_40_standard():
    r = crosscheck.load_check(booking(container_type="40GP", booked_volume_cm3=None, booked_packages=None),
                              [replace_line(plist(), 0, volume_cm3=55_000_000), plist("pl_dgbw_bw261107")])
    assert [(c.code, c.severity) for c in r.checks] == [("over_loadable_volume", "warning")]


def test_heavy_cargo_hits_the_road_limit_before_the_box_limit():
    heavy = replace_line(plist(), 0, gross_g=19_500_000, net_g=18_000_000)
    r = crosscheck.load_check(booking(booked_gross_g=None, booked_packages=None, booked_volume_cm3=None),
                              [heavy, plist("pl_dgbw_bw261107")])
    assert [(c.code, c.severity) for c in r.checks] == [("over_road_limit", "warning")]
    heavier = replace_line(plist(), 0, gross_g=27_000_000)
    r = crosscheck.load_check(booking(booked_gross_g=None, booked_packages=None, booked_volume_cm3=None),
                              [heavier, plist("pl_dgbw_bw261107")])
    assert [(c.code, c.severity) for c in r.checks] == [("over_max_payload", "error")]


def test_two_boxes_take_twice_the_cargo():
    big = replace_line(plist(), 0, volume_cm3=100_000_000)
    one = crosscheck.load_check(booking(booked_volume_cm3=None), [big, plist("pl_dgbw_bw261107")])
    two = crosscheck.load_check(booking(container_count=2, booked_volume_cm3=None), [big, plist("pl_dgbw_bw261107")])
    assert "over_container_volume" in [c.code for c in one.checks]
    assert "over_container_volume" not in [c.code for c in two.checks]


@given(st.integers(1, 30_000_000))
def test_booking_tolerance_is_five_percent_either_way(booked):
    pls = [plist(), plist("pl_dgbw_bw261107")]
    actual = sum(p.gross_g for p in pls)
    r = crosscheck.load_check(booking(booked_gross_g=booked, booked_packages=None, booked_volume_cm3=None), pls)
    flagged = "booked_weight_differs" in [c.code for c in r.checks]
    assert flagged == (abs(actual - booked) * 100 > booked * 5)
