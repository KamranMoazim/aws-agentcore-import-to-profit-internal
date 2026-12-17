"""Day 9: charge names, the quote and its estimate, the forwarder's bill, and the comparison."""
import copy
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin import bda
from truemargin.freight import bill as fb
from truemargin.freight.charges import ALLOCATIONS, BASES, BY_CODE, CHARGES, GROUPS, classify, payer, sellers
from truemargin.freight.quote import Quote, QuoteLine, estimate
from truemargin.incoterms import Party
from truemargin.money import Money

USD = "USD"
BOX = "ONEU7039187"


def usd(s):
    return Money.of(s, USD)


# ---- charges ------------------------------------------------------------------------------------

def test_every_charge_is_well_formed():
    assert len({c.code for c in CHARGES}) == len(CHARGES)
    for c in CHARGES:
        assert c.group in GROUPS and c.basis in BASES and c.allocation in ALLOCATIONS


@pytest.mark.parametrize("text, code", [
    ("Ocean Freight 40HC Yantian - Newark", "ocean_freight"),
    ("O/F", "ocean_freight"),
    ("BAF (bunker adjustment)", "bunker"),
    ("LSS low sulphur surcharge", "bunker"),
    ("GRI Dec 1", "peak_season"),
    ("Origin THC Yantian", "origin_thc"),
    ("OTHC", "origin_thc"),
    ("Destination THC Newark", "dest_thc"),
    ("DTHC", "dest_thc"),
    ("Documentation / D/O fee", "documentation"),
    ("Customs entry", "customs_entry"),
    ("Customs brokerage", "customs_entry"),
    ("ISF filing", "isf"),
    ("Importer Security Filing (10+2)", "isf"),
    ("Drayage Port Newark to Edison NJ", "drayage"),
    ("Chassis", "chassis"),
    ("Chassis split", "chassis"),
    ("Clean truck fee", "pier_fee"),
    ("Demurrage (terminal, Port Newark)", "demurrage"),
    ("Detention / per diem (carrier)", "detention"),
    ("Per Diem", "detention"),
    ("Duty advanced on entry 7XX-1042", "duty_advanced"),
    ("MPF", "duty_advanced"),
    ("Cargo insurance", "insurance"),
])
def test_classify(text, code):
    assert classify(text).code == code


def test_classify_unknown():
    assert classify("Handling and miscellaneous") is None
    assert classify("") is None


def test_who_pays_under_the_incoterm():
    assert payer("origin_thc", "FOB") is Party.SELLER
    assert payer("ocean_freight", "FOB") is Party.BUYER
    assert payer("ocean_freight", "CIF") is Party.SELLER
    assert payer("dest_thc", "FOB") is Party.BUYER
    assert payer("insurance", "FOB") is Party.BUYER       # nobody's obligation; the buyer pays if it insures
    assert payer("insurance", "CIF") is Party.SELLER
    assert payer("origin_thc", "EXW") is Party.BUYER


def test_sellers_needs_every_po_to_agree():
    assert sellers("origin_thc", ["FOB", "FOB"])
    assert not sellers("origin_thc", ["FOB", "EXW"])
    assert not sellers("origin_thc", [])


# ---- the quote ----------------------------------------------------------------------------------

def quote(**kw) -> Quote:
    body = load_json("example/freight_quote_bwf.json")
    lines = tuple(QuoteLine(ln["code"], usd(ln["amount"]), ln["basis"], ln.get("days", 0)) for ln in body["lines"])
    args = dict(ref="BWF-Q-26-0915", forwarder=body["forwarder"], lane=body["lane"],
                container_type=body["containerType"], valid_from=date.fromisoformat(body["validFrom"]),
                valid_to=date.fromisoformat(body["validTo"]), lines=lines)
    args.update(kw)
    return Quote(**args)


def test_the_running_example_quote_is_4200():
    est = estimate(quote(), containers=1, container_type="40HC", sailing=date(2026, 10, 28))
    assert est.total == usd("4200.00")
    assert est.notes == []
    chassis = next(ln for ln in est.lines if ln.code == "chassis")
    assert chassis.quantity == 2 and chassis.amount == usd("90.00")


def test_estimate_scales_by_basis():
    est = estimate(quote(), containers=3, container_type="40HC", bills=2, entries=1, sailing=date(2026, 10, 28))
    by = {ln.code: ln for ln in est.lines}
    assert by["ocean_freight"].amount == usd("7950.00")
    assert by["isf"].quantity == 2
    assert by["customs_entry"].quantity == 1
    assert by["chassis"].quantity == 6


def test_estimate_without_an_entry_drops_the_broker_fee():
    est = estimate(quote(), containers=1, container_type="40HC", entries=0, sailing=date(2026, 10, 28))
    assert "customs_entry" not in {ln.code for ln in est.lines}


def test_estimate_notes_other_equipment_and_an_expired_quote():
    est = estimate(quote(), containers=1, container_type="20GP", sailing=date(2026, 12, 15))
    assert len(est.notes) == 2
    assert "40HC" in est.notes[0] and "2026-12-15" in est.notes[1]
    assert est.total == usd("4200.00")      # still priced: a person reads the notes


@pytest.mark.parametrize("kw, msg", [
    (dict(code="tea", amount=usd("1"), basis="container"), "unknown charge"),
    (dict(code="insurance", amount=usd("1"), basis="percent"), "per unit"),
    (dict(code="chassis", amount=usd("45"), basis="day"), "days"),
    (dict(code="ocean_freight", amount=Money.of("1", "EUR"), basis="container"), "USD"),
])
def test_quote_line_refuses(kw, msg):
    with pytest.raises(ValueError, match=msg):
        QuoteLine(**kw)


def test_estimate_needs_a_container():
    with pytest.raises(ValueError):
        estimate(quote(), containers=0, container_type="40HC", sailing=date(2026, 10, 28))


@given(st.integers(1, 20), st.integers(1, 5))
def test_estimate_is_linear_in_containers(n, bills):
    one = estimate(quote(), containers=1, container_type="40HC", bills=bills, entries=1, sailing=date(2026, 10, 28))
    many = estimate(quote(), containers=n, container_type="40HC", bills=bills, entries=1, sailing=date(2026, 10, 28))
    per_box = sum((ln.amount for ln in one.lines if BY_CODE[ln.code].basis in ("container", "day")), usd("0"))
    assert many.total - one.total == Money(per_box.minor * (n - 1), USD)


# ---- the bill -----------------------------------------------------------------------------------

def parse(name="fwd_bwf_4471", **changes):
    result = copy.deepcopy(load_json(f"bda/{name}.result.json"))
    for path, value in changes.items():
        node = result["inference_result"]
        *head, leaf = path.split(".")
        for part in head:
            node = node[int(part)] if part.isdigit() else node[part]
        node[leaf] = value
    return fb.from_extraction(bda.normalize(result))


def codes(p):
    return sorted(c.code for c in p.checks)


def test_blueprint_is_a_valid_bda_custom_schema():
    b = bda.load_blueprint("forwarder_invoice")
    assert b["class"] and b["type"] == "object"
    assert set(b["properties"]) >= {"vendor_name", "invoice_number", "invoice_date", "bl_number", "line_items",
                                    "total_amount", "currency"}


def test_fixture_matches_the_written_document():
    doc = load_json("example/fwd_bwf_4471.json")
    assert load_json("bda/fwd_bwf_4471.result.json")["inference_result"]["total_amount"] == doc["total_amount"]


def test_reads_the_freight_bill():
    p = parse()
    assert p.ok, p.checks
    b = p.bill
    assert (b.bill_ref, b.vendor, b.bill_date, b.bl_number) == ("BWF-INV-26-4471", "Bluewater Freight",
                                                                date(2026, 12, 28), "BWFNYC2611087")
    assert b.total == usd("4485.00") == b.freight
    assert b.advanced == usd("0")
    chassis = next(ln for ln in b.lines if ln.code == "chassis")
    assert chassis.quantity == 4 and chassis.container == BOX and chassis.amount == usd("180.00")
    assert next(ln for ln in b.lines if ln.code == "documentation").container is None


def test_reads_the_free_time_bill():
    p = parse("fwd_bwf_0009")
    assert p.ok
    assert [ln.code for ln in p.bill.lines] == ["demurrage", "detention"]
    assert p.bill.total == usd("675.00")


@pytest.mark.parametrize("changes, code", [
    ({"line_items.0.amount": "2700.00"}, "bill_line_mismatch"),
    ({"total_amount": "4500.00"}, "bill_total_mismatch"),
    ({"currency": "CNY"}, "not_usd_bill"),
    ({"line_items.1.description": "Handling and miscellaneous"}, "unknown_charge"),
    ({"invoice_number": ""}, "missing_field"),
    ({"invoice_date": "the 40th of Smarch"}, "unreadable_date"),
    ({"line_items.8.quantity": "four"}, "unreadable_quantity"),
    ({"total_amount": "lots"}, "unreadable_amount"),
    ({"line_items": []}, "no_lines"),
])
def test_bill_checks(changes, code):
    p = parse(**changes)
    assert not p.ok and p.bill is None
    assert code in codes(p)


def test_an_advanced_duty_line_is_not_freight():
    result = copy.deepcopy(load_json("bda/fwd_bwf_4471.result.json"))
    inf = result["inference_result"]
    inf["line_items"].append({"description": "Duty advanced on entry", "container_number": "", "quantity": "1",
                              "unit_price": "1000.00", "amount": "1000.00"})
    inf["total_amount"] = "5485.00"
    b = fb.from_extraction(bda.normalize(result)).bill
    assert b.freight == usd("4485.00") and b.advanced == usd("1000.00")


# ---- against the accrual ------------------------------------------------------------------------

def accrued():
    est = estimate(quote(), containers=1, container_type="40HC", sailing=date(2026, 10, 28))
    return [fb.Accrued(ln.code, ln.quantity, ln.unit, ln.amount, BOX if BY_CODE[ln.code].basis in
                       ("container", "day") else None) for ln in est.lines]


def record(**kw):
    args = dict(container=BOX, demurrage_days=2, demurrage=usd("300.00"), detention_days=2,
                detention=usd("250.00"), full_out=date(2026, 12, 10), empty_in=date(2026, 12, 16))
    args.update(kw)
    return fb.FreeTimeRecord(**args)


def kinds(cmp):
    return sorted((d.kind, d.code) for d in cmp.differences)


def test_the_running_example_bill_against_the_accrual():
    c = fb.compare(parse().bill, accrued(), terms=["FOB", "FOB"], free_time={BOX: record()}, final=True)
    assert c.billed == usd("4485.00") and c.accrued == usd("4200.00") and c.variance == usd("285.00")
    assert kinds(c) == [("amount_differs", "chassis"), ("seller_pays", "origin_thc")]
    chassis = next(d for d in c.differences if d.code == "chassis")
    assert chassis.amount == usd("90.00") and "4 billed against 2 quoted" in chassis.message
    thc = next(d for d in c.differences if d.code == "origin_thc")
    assert thc.amount == usd("195.00") and "FOB" in thc.message
    assert thc.key("BWF-INV-26-4471") == "freight:BWF-INV-26-4471:seller_pays:origin_thc"


def test_origin_thc_under_exw_is_just_not_quoted():
    c = fb.compare(parse().bill, accrued(), terms=["EXW"], free_time={}, final=True)
    assert ("not_quoted", "origin_thc") in kinds(c)


def test_a_final_bill_missing_a_quoted_charge():
    p = parse(**{"line_items.6.description": "Chassis", "line_items.6.quantity": "1", "line_items.6.unit_price":
                 "35.00", "line_items.6.amount": "35.00"})
    assert p.ok
    c = fb.compare(p.bill, accrued(), terms=["FOB"], free_time={}, final=True)
    assert ("not_billed", "isf") in kinds(c)
    not_final = fb.compare(p.bill, accrued(), terms=["FOB"], free_time={}, final=False)
    assert ("not_billed", "isf") not in kinds(not_final)


def test_a_rate_difference_says_so():
    p = parse(**{"line_items.0.unit_price": "2750.00", "line_items.0.amount": "2750.00", "total_amount": "4585.00"})
    c = fb.compare(p.bill, accrued(), terms=["FOB"], free_time={}, final=True)
    of = next(d for d in c.differences if d.code == "ocean_freight")
    assert of.kind == "amount_differs" and "rate $2,750.00 against $2,650.00" in of.message


def test_the_free_time_bill_against_the_terminal_dates():
    b = parse("fwd_bwf_0009").bill
    c = fb.compare(b, [], terms=["FOB"], free_time={BOX: record()}, final=False)
    assert kinds(c) == [("free_time_differs", "detention")]
    d = c.differences[0]
    assert d.amount == usd("125.00") and d.container == BOX
    assert "billed 3 days" in d.message and "give 2 days" in d.message
    assert d.key(b.bill_ref) == "freight:BWF-INV-27-0009:free_time_differs:detention:ONEU7039187"


def test_free_time_billed_late_and_check_the_date():
    b = parse("fwd_bwf_0009").bill
    late = record(full_out=date(2026, 10, 1), empty_in=date(2026, 11, 20))     # 99 and 49 days before Jan 8
    c = fb.compare(b, [], terms=["FOB"], free_time={BOX: late}, final=False)
    assert ("free_time_billed_late", "demurrage") in kinds(c)
    assert ("free_time_check_date", "detention") in kinds(c)
    assert fb.fmc_deadline(date(2026, 12, 16)) == date(2027, 2, 14)


def test_free_time_without_a_container_or_terminal_dates():
    b = parse("fwd_bwf_0009", **{"line_items.0.container_number": "",
                                  "line_items.0.description": "Demurrage"}).bill
    c = fb.compare(b, [], terms=["FOB"], free_time={}, final=False)
    assert ("free_time_no_container", "demurrage") in kinds(c)
    assert ("free_time_differs", "detention") in kinds(c)


def test_which_bill_is_final():
    freight, dd = parse().bill, parse("fwd_bwf_0009").bill
    assert fb.final_on(freight, [date(2026, 12, 16)])
    assert not fb.final_on(freight, [date(2026, 12, 16), None])
    assert not fb.final_on(freight, [])
    assert not fb.final_on(dd, [date(2026, 12, 16)])


def test_each_bill_is_compared_with_what_it_settles():
    dd = [fb.Accrued("demurrage", Decimal(2), usd("150"), usd("300.00"), BOX),
          fb.Accrued("detention", Decimal(2), usd("125"), usd("250.00"), BOX)]
    freight = fb.compare(parse().bill, accrued() + dd, terms=["FOB"], free_time={BOX: record()}, final=True)
    assert freight.accrued == usd("4200.00") and freight.variance == usd("285.00")
    free_time = fb.compare(parse("fwd_bwf_0009").bill, accrued() + dd, terms=["FOB"], free_time={BOX: record()},
                           final=False)
    assert free_time.accrued == usd("550.00") and free_time.variance == usd("125.00")
