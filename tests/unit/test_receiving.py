"""Day 11: receipts as counted, their fingerprint, and the check against the ASN."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from integrations.cin7.receipts import our_po_number, parse_advanced_purchase, stock_level
from tests.conftest import load_json
from truemargin.inventory.stock import on_hand_by_sku
from truemargin.money import Money
from truemargin.receiving import asn, sku_map
from truemargin.receiving.receipt import BadReceipt, Count, Receipt, parse_quantity, split_location


def body(rec: str, i: int) -> dict:
    return load_json(f"cin7/{rec}")["exchanges"][i]["response"]["body"]


def receipt(*counts, po="PO-1042", task="t1", on=date(2026, 11, 24), updated=None) -> Receipt:
    return Receipt("cin7", task, "p1", po, "Harborview 3PL - Newark", on,
                   tuple(Count(*c) for c in counts), external_updated_at=updated)


# ---- quantities and bins -------------------------------------------------------------------------

@pytest.mark.parametrize("v,want", [(240, 240), ("240", 240), (Decimal("240.0000"), 240), (" 95 ", 95), (0, 0)])
def test_quantities_are_whole_units(v, want):
    assert parse_quantity(v) == want


@pytest.mark.parametrize("v", [240.0, Decimal("95.5"), "-3", "ten", None, True, "NaN"])
def test_quantities_we_refuse(v):
    with pytest.raises(BadReceipt):
        parse_quantity(v)


@given(st.integers(min_value=0, max_value=10**9))
def test_any_whole_decimal_count_reads_back(n):
    assert parse_quantity(Decimal(n).quantize(Decimal("0.0001"))) == n


def test_bins_come_after_the_last_colon():
    assert split_location("Harborview 3PL - Newark: QUARANTINE") == ("Harborview 3PL - Newark", "QUARANTINE")
    assert split_location("Harborview 3PL - Newark: a-01") == ("Harborview 3PL - Newark", "A-01")
    assert split_location("Harborview 3PL - Newark") == ("Harborview 3PL - Newark", "")


def test_a_damage_bin_is_damaged_stock():
    r = receipt(("OAK-SIDE-NAT", 237, "A-01"), ("OAK-SIDE-NAT", 3, "QUARANTINE"), ("LAMP-CER-SAGE", 95, "A-04"))
    by = {ln.sku: ln for ln in r.lines}
    assert (by["OAK-SIDE-NAT"].received, by["OAK-SIDE-NAT"].damaged, by["OAK-SIDE-NAT"].accepted) == (240, 3, 237)
    assert (by["LAMP-CER-SAGE"].received, by["LAMP-CER-SAGE"].damaged) == (95, 0)


def test_a_receipt_needs_lines():
    with pytest.raises(BadReceipt):
        Receipt("cin7", "t", "p", "PO-1042", "w", date(2026, 11, 24), ())


# ---- the fingerprint ------------------------------------------------------------------------------

counts = st.lists(st.tuples(st.sampled_from(["OAK-SIDE-NAT", "LAMP-CER-SAGE", "THROW-LIN-130"]),
                            st.integers(min_value=0, max_value=500),
                            st.sampled_from(["A-01", "A-04", "QUARANTINE", ""])), min_size=1, max_size=8)


@given(counts, st.randoms(), st.datetimes(timezones=st.just(timezone.utc)))
def test_hash_ignores_line_order_and_last_updated(cs, rnd, when):
    shuffled = list(cs)
    rnd.shuffle(shuffled)
    assert receipt(*cs).content_hash == receipt(*shuffled, updated=when).content_hash


@given(counts, st.integers(min_value=1, max_value=5))
def test_hash_changes_when_a_count_changes(cs, extra):
    changed = [cs[0][:1] + (cs[0][1] + extra,) + cs[0][2:]] + list(cs[1:])
    assert receipt(*cs).content_hash != receipt(*changed).content_hash


@given(counts)
def test_lines_add_up_to_the_counts(cs):
    r = receipt(*cs)
    assert sum(ln.received for ln in r.lines) == sum(c[1] for c in cs)
    assert sum(ln.damaged for ln in r.lines) == sum(c[1] for c in cs if c[2] == "QUARANTINE")
    assert all(0 <= ln.accepted <= ln.received for ln in r.lines)


def test_moving_units_to_quarantine_changes_the_hash():
    a = receipt(("OAK-SIDE-NAT", 240, "A-01"))
    b = receipt(("OAK-SIDE-NAT", 237, "A-01"), ("OAK-SIDE-NAT", 3, "QUARANTINE"))
    assert a.content_hash != b.content_hash
    assert a.content_hash != receipt(("OAK-SIDE-NAT", 240, "A-01"), on=date(2026, 11, 25)).content_hash


# ---- Cin7 JSON to receipts ------------------------------------------------------------------------------

def test_pass_1_is_one_receipt_with_three_damaged_tables():
    p = parse_advanced_purchase(body("poll_2026-11-24.json", 1))
    assert (p.po_number, p.status, p.closed, p.drafts, p.problems) == ("PO-1042", "RECEIVED", True, (), ())
    (r,) = p.receipts
    assert r.task_id == "3f9a6d10-2411-4c7e-8b21-0a5d1c242411" and r.received_on == date(2026, 11, 24)
    assert r.warehouse == "Harborview 3PL - Newark"
    assert [(ln.sku, ln.received, ln.damaged, ln.supplier_sku) for ln in r.lines] == [
        ("LAMP-CER-SAGE", 95, 0, "LY-LP-2210"), ("OAK-SIDE-NAT", 240, 3, "LY-ST-0458")]
    assert r.external_updated_at == datetime(2026, 11, 24, 16, 42, 7, tzinfo=timezone.utc)


def test_the_repost_of_pass_1_has_the_same_fingerprint():
    first = parse_advanced_purchase(body("poll_2026-11-24.json", 1)).receipts[0]
    again = parse_advanced_purchase(body("poll_2026-11-25.json", 2)).receipts[0]
    assert first.external_updated_at != again.external_updated_at
    assert first.content_hash == again.content_hash


def test_a_draft_count_is_not_a_receipt():
    p = parse_advanced_purchase(body("poll_2026-11-24.json", 2))
    assert p.receipts == () and p.drafts == ("3f9a6d10-2511-4c7e-8b21-0a5d1c252511",) and not p.closed


def test_pass_2_adds_up_the_part_carton():
    p = parse_advanced_purchase(body("poll_2026-11-25.json", 3))
    assert [(ln.sku, ln.received) for ln in p.receipts[0].lines] == [("THROW-LIN-130", 400), ("THROW-LIN-150", 203)]
    assert p.closed


def test_voided_tasks_and_unreceived_lines_are_skipped_and_bad_ones_reported():
    doc = body("poll_2026-11-24.json", 1)
    doc = {**doc, "StockReceived": [
        {"TaskID": "v", "Status": "VOIDED", "Lines": doc["StockReceived"][0]["Lines"]},
        {"TaskID": "half", "Status": "AUTHORISED", "Lines": [
            {**doc["StockReceived"][0]["Lines"][0], "Quantity": Decimal("2.5")}]},
        {"TaskID": "none", "Status": "AUTHORISED", "Lines": [
            {**doc["StockReceived"][0]["Lines"][0], "Received": False}]}]}
    p = parse_advanced_purchase(doc)
    assert p.receipts == ()
    assert p.problems == ("half: quantity 2.5 is not a whole number of units", "none: no received lines")


def test_help_centre_spellings_are_read_too():
    doc = body("poll_2026-11-24.json", 1)
    line = doc["StockReceived"][0]["Lines"][2]
    alt = {k: v for k, v in line.items() if k not in ("Date", "Received", "BatchSN")}
    alt.update(DateReceived="2026-11-24T00:00:00", IsReceived=True, Batch="")
    p = parse_advanced_purchase({**doc, "StockReceived": [{"TaskID": "x", "Status": "AUTHORISED", "Lines": [alt]}]})
    assert p.receipts[0].lines[0].received == 95


def test_only_our_po_numbers():
    assert our_po_number(" po-1042 ") == "PO-1042"
    assert our_po_number("RMA-2207") is None and our_po_number("") is None


def test_stock_on_hand_keeps_damage_bins_out_of_sellable():
    rec = load_json("cin7/stock_on_hand_2026-11-25.json")
    rows = [r for ex in rec["exchanges"] for r in ex["response"]["body"]["ProductAvailabilityList"]]
    levels = [stock_level(r) for r in rows]
    assert on_hand_by_sku(levels) == {
        "LAMP-CER-SAGE": {"on_hand": 95, "damaged": 0, "sellable": 95},
        "OAK-SIDE-NAT": {"on_hand": 240, "damaged": 3, "sellable": 237},
        "THROW-LIN-130": {"on_hand": 398, "damaged": 0, "sellable": 398},     # planted for day 15: 400 received
        "THROW-LIN-150": {"on_hand": 203, "damaged": 0, "sellable": 203}}


# ---- the SKU stub --------------------------------------------------------------------------------------------

def test_stub_maps_the_four_example_items_both_ways():
    assert sku_map.sku_for("fsly", "ly-lp-2210") == "LAMP-CER-SAGE"
    assert sku_map.item_for("THROW-LIN-150") == ("DGBW", "BW-TH-15020")
    assert sku_map.sku_for("FSLY", "LY-XX-0001") is None and len(sku_map.STUB) == 4


# ---- receipts against the ASN ------------------------------------------------------------------------------------

USD = lambda s: Money.of(s, "USD")  # noqa: E731
CNY = lambda s: Money.of(s, "CNY")  # noqa: E731
ASN = [
    asn.AsnLine("PO-1042", "FSLY", "LY-ST-0458", "OAK-SIDE-NAT", 240, 240, USD("48.50")),
    asn.AsnLine("PO-1042", "FSLY", "LY-LP-2210", "LAMP-CER-SAGE", 100, 95, USD("22.00")),
    asn.AsnLine("PO-1043", "DGBW", "BW-TH-13017", "THROW-LIN-130", 400, 400, CNY("68.00")),
    asn.AsnLine("PO-1043", "DGBW", "BW-TH-15020", "THROW-LIN-150", 192, 192, CNY("85.50")),
    asn.AsnLine("PO-1043", "DGBW", "BW-TH-15020", "THROW-LIN-150", 8, 8, CNY("85.50")),
]
PASS_1 = parse_advanced_purchase(body("poll_2026-11-24.json", 1)).receipts[0]
PASS_2 = parse_advanced_purchase(body("poll_2026-11-25.json", 3)).receipts[0]


def codes(rep):
    return [(f.code, f.sku, f.quantity, f.percent_bp, f.amount) for f in rep.findings]


def test_after_pass_1_damage_and_the_short_lamps_throws_awaited():
    rep = asn.compare("SHP-1042", ASN, [PASS_1], {"PO-1042"})
    assert codes(rep) == [("short_packed", "LAMP-CER-SAGE", 5, 500, USD("110.00")),
                          ("damaged", "OAK-SIDE-NAT", 3, 125, USD("145.50"))]
    assert {r.sku: r.status for r in rep.rows} == {"LAMP-CER-SAGE": "closed", "OAK-SIDE-NAT": "closed",
                                                   "THROW-LIN-130": "awaiting", "THROW-LIN-150": "awaiting"}


def test_after_pass_2_the_three_extra_throws():
    rep = asn.compare("SHP-1042", ASN, [PASS_1, PASS_2], {"PO-1042", "PO-1043"})
    assert codes(rep) == [("short_packed", "LAMP-CER-SAGE", 5, 500, USD("110.00")),
                          ("damaged", "OAK-SIDE-NAT", 3, 125, USD("145.50")),
                          ("over", "THROW-LIN-150", 3, 150, CNY("256.50"))]
    row = next(r for r in rep.rows if r.sku == "THROW-LIN-150")
    assert (row.stated, row.packed, row.received, row.accepted) == (200, 200, 203, 203)
    oak = next(r for r in rep.rows if r.sku == "OAK-SIDE-NAT")
    assert (oak.received, oak.damaged, oak.accepted) == (240, 3, 237)
    assert [f.raise_exception for f in rep.findings] == [False, True, False]


def test_damage_under_fob_is_ours_and_under_ddp_the_suppliers():
    damaged = lambda rep: next(f for f in rep.findings if f.code == "damaged")  # noqa: E731
    fob = damaged(asn.compare("SHP-1042", ASN[:1], [PASS_1], set()))
    assert "FOB" in fob.message and "cargo insurance" in fob.message and fob.owner_role == "ops"
    ddp_line = asn.AsnLine("PO-1042", "FSLY", "LY-ST-0458", "OAK-SIDE-NAT", 240, 240, USD("48.50"), "DDP")
    ddp = damaged(asn.compare("SHP-1042", [ddp_line], [PASS_1], set()))
    assert "against the supplier" in ddp.message


def test_no_short_until_the_warehouse_closes_the_po():
    partial = receipt(("THROW-LIN-130", 200, "B-02"), po="PO-1043")
    rep = asn.compare("SHP-1042", ASN[2:3], [partial], set())
    assert rep.findings == () and rep.rows[0].status == "receiving"
    rep = asn.compare("SHP-1042", ASN[2:3], [partial], {"PO-1043"})
    assert codes(rep) == [("short_in_transit", "THROW-LIN-130", 200, 5000, CNY("13600.00"))]


def test_cartons_lost_on_the_way_and_packed_short_are_two_findings():
    lamps = receipt(("LAMP-CER-SAGE", 90, "A-04"))
    rep = asn.compare("SHP-1042", ASN[1:2], [lamps], {"PO-1042"})
    assert [(f.code, f.quantity, f.owner_role) for f in rep.findings] == [
        ("short_in_transit", 5, "ops"), ("short_packed", 5, "ap_clerk")]


def test_a_sku_nobody_announced():
    stray = receipt(("LAMP-CER-SAGE", 95, "A-04"), ("VASE-GLS-AMB", 12, "A-09"))
    rep = asn.compare("SHP-1042", ASN[1:2], [stray], {"PO-1042"})
    f = next(f for f in rep.findings if f.code == "not_on_asn")
    assert (f.sku, f.quantity, f.raise_exception, f.amount) == ("VASE-GLS-AMB", 12, True, None)


@given(stated=st.integers(1, 1000), packed=st.integers(0, 1000), received=st.integers(0, 1200),
       damaged_share=st.integers(0, 100))
def test_findings_account_for_every_unit(stated, packed, received, damaged_share):
    """Closed PO: shorts add up to stated - received, over to received - stated, and money follows units."""
    damaged = received * damaged_share // 100
    line = asn.AsnLine("PO-1042", "FSLY", "LY-LP-2210", "LAMP-CER-SAGE", stated, packed, USD("22.00"))
    counts = [("LAMP-CER-SAGE", received - damaged, "A-04"), ("LAMP-CER-SAGE", damaged, "QUARANTINE")]
    rep = asn.compare("SHP-1042", [line], [receipt(*counts)], {"PO-1042"})
    by = {}
    for f in rep.findings:
        by[f.code] = by.get(f.code, 0) + f.quantity
        assert f.amount == USD("22.00").times(f.quantity)
        assert f.quantity > 0
    short = by.get("short_packed", 0) + by.get("short_in_transit", 0)
    if received <= stated and packed <= stated:
        assert short == stated - received
    assert by.get("over", 0) == max(received - stated, 0)
    assert by.get("damaged", 0) == damaged


def test_percent_in_basis_points_rounds_half_even():
    assert asn.percent_bp(3, 200) == 150 and asn.percent_bp(1, 3) == 3333 and asn.percent_bp(1, 0) is None
    assert asn.percent_bp(1, 80000) == 0 and asn.percent_bp(3, 80000) == 0 and asn.percent_bp(5, 40000) == 1
