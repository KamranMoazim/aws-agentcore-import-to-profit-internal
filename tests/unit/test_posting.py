"""Day 17: the running example's journal, from deposits to the final freight bill."""
import copy
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from tests.support.fx import rates_by_currency
from truemargin import ledger, posting
from truemargin.ledger import Side
from truemargin.money import Money
from truemargin.posting import Event, Journal, LinesFacts

D, C = Side.DEBIT, Side.CREDIT

RATES = rates_by_currency()


def usd(s):
    return Money.of(s, "USD")


def events():
    return [Event.from_eventbridge(e) for e in load_json("ledger/shp_1042_events.json")["events"]]


def facts(entries=None):
    return LinesFacts(entries, RATES)


def journal(n=None):
    j = Journal(rates=RATES)
    for e in events()[:n]:
        j.post(e)
    return j


def lines_of(entry):
    return [(ln.account, ln.side, ln.usd) for ln in entry.lines]


def bal(j, account, **dims):
    return facts(j.entries).balance(account, **dims)


def test_deposits_are_prepayments():
    j = journal(2)
    assert lines_of(j.entries[0]) == [("1200", D, usd("4152.00")), ("1000", C, usd("4152.00"))]
    cny = j.entries[1].lines[0]
    assert (cny.account, cny.amount, cny.usd) == ("1210", Money.of("13290.00", "CNY"), usd("1865.26"))
    assert j.entries[0].key == "event:pay:MCY-260905-01"


def test_loaded_on_board_moves_deposits_and_books_the_balances():
    e = journal(3).entries[2]
    got = {(ln.account, ln.po_number): (ln.side, ln.amount, ln.usd) for ln in e.lines}
    assert got[("1300", "PO-1042")] == (D, usd("13840.00"), usd("13840.00"))
    assert got[("1200", "PO-1042")] == (C, usd("4152.00"), usd("4152.00"))
    assert got[("2000", "PO-1042")] == (C, usd("9688.00"), usd("9688.00"))
    # PO-1043: the deposit at what it cost, the balance at the booking rate
    assert got[("1210", "PO-1043")] == (C, Money.of("13290.00", "CNY"), usd("1865.26"))
    assert got[("2010", "PO-1043")] == (C, Money.of("31010.00", "CNY"), usd("4331.01"))
    assert got[("1300", "PO-1043")] == (D, usd("6196.27"), usd("6196.27"))
    assert all(ln.shipment_ref == "SHP-1042" for ln in e.lines)


def test_accrual_at_departure():
    e = journal(4).entries[3]
    assert lines_of(e) == [("1300", D, usd("9894.45")), ("2100", C, usd("4200.00")), ("2110", C, usd("5694.45"))]


def test_entry_summary_clears_the_duty_accrual_and_the_difference_stays_in_transit():
    e = journal(6).entries[5]
    assert lines_of(e) == [("2110", D, usd("5694.45")), ("1300", D, usd("27.73")), ("2000", C, usd("5722.18"))]


def test_receipt_moves_transit_to_inventory_and_claims_the_short_lamps():
    j = journal(7)
    e = j.entries[6]
    assert lines_of(e) == [("1310", D, usd("29848.45")), ("1320", D, usd("110.00")), ("1300", C, usd("29958.45"))]
    assert e.lines[1].sku == "LAMP-CER-SAGE" and e.lines[1].supplier_code == "FSLY"
    assert bal(j, "1300") == usd("0.00")


def test_freight_bill_after_receipt_lands_on_inventory():
    e = journal().entries[7]
    assert lines_of(e) == [("2100", D, usd("4200.00")), ("1310", D, usd("285.00")), ("2000", C, usd("4485.00"))]


def test_the_full_journal_ties():
    j = journal()
    tb = {b.account.code: b.balance for b in ledger.trial_balance([ln for e in j.entries for ln in e.lines])}
    assert tb == {
        "1000": -1570526, "1200": 0, "1210": 0, "1300": 0, "1310": 3013345, "1320": 11000,
        "2000": 1020718, "2010": 433101, "2100": 0, "2110": 0}
    debit = sum(v for k, v in tb.items() if ledger.ACCOUNTS[k].normal_side is D)
    credit = sum(v for k, v in tb.items() if ledger.ACCOUNTS[k].normal_side is C)
    assert debit == credit
    assert facts(j.entries).foreign("2010") == Money.of("31010.00", "CNY")


def test_events_are_idempotent_by_business_id():
    j = journal()
    again = Event.from_eventbridge({**load_json("ledger/shp_1042_events.json")["events"][0], "id": "eb-retry"})
    assert j.post(again) is j.entries[0]
    assert len(j.entries) == 8


def test_eventbridge_id_is_the_fallback_key():
    raw = copy.deepcopy(load_json("ledger/shp_1042_events.json")["events"][0])
    del raw["detail"]["event_id"]
    assert Event.from_eventbridge(raw).id == "eb-0001"
    with pytest.raises(posting.Unsupported):
        Event.from_eventbridge({**raw, "source": "aws.s3"})


def test_receipt_before_loading_or_the_estimate_waits():
    receipt = events()[6]
    with pytest.raises(posting.NotReady):
        posting.entry_for(receipt, facts())
    with pytest.raises(posting.NotReady, match="Costs Accrued"):
        posting.entry_for(receipt, facts(journal(3).entries))


def test_freight_bill_in_transit_goes_to_transit_and_a_cheaper_bill_credits_it():
    j = journal(4)
    bill = events()[7]
    cheaper = Event(bill.id, bill.type, {**bill.detail, "amount": "3950.00"})
    e = posting.entry_for(cheaper, facts(j.entries))
    assert lines_of(e) == [("2100", D, usd("4200.00")), ("1300", C, usd("250.00")), ("2000", C, usd("3950.00"))]


def test_partial_bill_clears_only_what_it_covers():
    j = journal(4)
    bill = events()[7]
    drayage = Event("bill:drayage", bill.type, {**bill.detail, "amount": "650.00", "final": False})
    e = j.post(drayage)
    assert lines_of(e) == [("2100", D, usd("650.00")), ("2000", C, usd("650.00"))]
    assert bal(j, "2100", shipment_ref="SHP-1042") == usd("3550.00")


def test_a_bill_before_the_departure_estimate_waits():
    j = journal(3)
    for bill in (events()[7], events()[5]):
        with pytest.raises(posting.NotReady, match="estimate"):
            posting.entry_for(bill, facts(j.entries))


def test_loading_before_the_deposits_waits():
    j = journal(1)
    with pytest.raises(posting.NotReady, match="PO-1043"):
        posting.entry_for(events()[2], facts(j.entries))


def test_loading_with_more_deposit_than_the_po_asks_is_refused():
    j = journal(2)
    ev = events()[2]
    detail = copy.deepcopy(ev.detail)
    detail["pos"][0]["deposit"] = "4000.00"
    with pytest.raises(ledger.Invalid, match="asks for"):
        posting.entry_for(Event(ev.id, ev.type, detail), facts(j.entries))


def brightway_payment():
    return Event.from_eventbridge(load_json("ledger/brightway_payment.json")["events"][0])


def test_cny_balance_payment_books_realized_fx():
    j = journal(3)
    e = posting.entry_for(brightway_payment(), facts(j.entries))
    got = {ln.account: (ln.side, ln.amount, ln.usd) for ln in e.lines}
    assert got["2010"] == (D, Money.of("31010.00", "CNY"), usd("4331.01"))
    assert got["1000"] == (C, usd("4364.53"), usd("4364.53"))
    assert got["7000"] == (D, usd("33.52"), usd("33.52"))
    j.entries.append(e)
    assert facts(j.entries).foreign("2010") == Money.of("0.00", "CNY")
    assert bal(j, "2010") == usd("0.00")


def test_a_payment_at_a_better_rate_is_a_gain():
    j = journal(3)
    ev = brightway_payment()
    e = posting.entry_for(Event(ev.id, ev.type, {**ev.detail, "usd_paid": "4300.00"}), facts(j.entries))
    got = {ln.account: (ln.side, ln.usd) for ln in e.lines}
    assert got["7000"] == (C, usd("31.01"))


def test_a_part_payment_carries_its_share_of_the_booked_dollars():
    j = journal(3)
    ev = brightway_payment()
    half = posting.entry_for(Event("p1", ev.type, {**ev.detail, "amount": "15505.00", "usd_paid": "2180.00"}),
                             facts(j.entries))
    got = {ln.account: ln.usd for ln in half.lines}
    assert got["2010"] == usd("2165.50")
    j.entries.append(half)
    rest = posting.entry_for(Event("p2", ev.type, {**ev.detail, "amount": "15505.00", "usd_paid": "2184.53"}),
                             facts(j.entries))
    j.entries.append(rest)
    assert bal(j, "2010") == usd("0.00")
    assert facts(j.entries).balance("7000") == usd("33.52")


def test_paying_more_yuan_than_is_owed_waits():
    j = journal(3)
    ev = brightway_payment()
    with pytest.raises(posting.NotReady):
        posting.entry_for(Event(ev.id, ev.type, {**ev.detail, "amount": "40000.00"}), facts(j.entries))


def test_a_cny_payment_needs_the_dollars_the_bank_charged():
    j = journal(3)
    ev = brightway_payment()
    with pytest.raises(ledger.Invalid, match="usd_paid"):
        posting.entry_for(Event(ev.id, ev.type, {k: v for k, v in ev.detail.items() if k != "usd_paid"}),
                          facts(j.entries))


def test_the_balance_is_booked_at_the_rate_in_force_on_the_invoice_date():
    j = journal(2)
    ev = events()[2]
    assert ev.detail["pos"][1]["rate_date"] == "2026-10-24"
    e = posting.entry_for(ev, facts(j.entries))
    (ln,) = [x for x in e.lines if x.account == "2010"]
    assert ln.usd == usd("4331.01")
    detail = copy.deepcopy(ev.detail)
    detail["pos"][1]["rate"] = "7.1000"
    e = posting.entry_for(Event(ev.id, ev.type, detail), facts(j.entries))
    (ln,) = [x for x in e.lines if x.account == "2010"]
    assert ln.usd == usd("4367.61")


def test_loading_waits_for_the_rate():
    j = journal(2)
    with pytest.raises(posting.NotReady, match="rate"):
        posting.entry_for(events()[2], LinesFacts(j.entries))


def test_balance_paid_before_title_passes_waits():
    with pytest.raises(posting.NotReady):
        posting.entry_for(events()[4], facts(journal(2).entries))


def test_unknown_event_and_missing_fields():
    with pytest.raises(posting.Unsupported):
        posting.entry_for(Event("x", "Container Painted", {}), facts())
    bad = events()[0]
    with pytest.raises(ledger.Invalid, match="amount"):
        posting.entry_for(Event(bad.id, bad.type, {k: v for k, v in bad.detail.items() if k != "amount"}),
                          facts())
    with pytest.raises(ledger.Invalid, match="rate"):
        j = journal(2)
        ev = events()[2]
        detail = copy.deepcopy(ev.detail)
        del detail["pos"][1]["rate_date"]
        posting.entry_for(Event(ev.id, ev.type, detail), facts(j.entries))


def test_deposits_larger_than_the_goods_are_refused():
    j = journal(2)
    ev = events()[2]
    detail = copy.deepcopy(ev.detail)
    detail["pos"][0]["goods_value"] = "4000.00"
    del detail["pos"][0]["deposit"]
    with pytest.raises(ledger.Invalid, match="exceed"):
        posting.entry_for(Event(ev.id, ev.type, detail), facts(j.entries))


def test_every_rule_names_accounts_in_the_chart():
    for role, by_cur in posting.ROLES.items():
        for cur, code in by_cur.items():
            assert ledger.ACCOUNTS[code].currency == cur, role


@given(st.integers(min_value=0, max_value=10**8), st.integers(min_value=1, max_value=10**8))
def test_any_bill_against_any_accrual_balances_and_clears(accrued, actual):
    j = journal(3)
    j.entries.append(ledger.Entry("t:acc", j.entries[-1].entry_date, "acc", (
        ledger.Line("1300", D, Money(accrued or 1, "USD"), shipment_ref="SHP-1042"),
        ledger.Line("2100", C, Money(accrued or 1, "USD"), shipment_ref="SHP-1042")),
        source="Costs Accrued", source_ref="SHP-1042"))
    bill = events()[7]
    ev = Event("b", bill.type, {**bill.detail, "amount": str(Money(actual, "USD").as_decimal())})
    e = posting.entry_for(ev, facts(j.entries))
    j.entries.append(e)
    assert bal(j, "2100", shipment_ref="SHP-1042") == usd("0.00")


def test_same_event_id_with_other_content_is_refused():
    j = journal(1)
    ev = events()[0]
    with pytest.raises(posting.EventReused):
        j.post(Event(ev.id, ev.type, {**ev.detail, "amount": "4125.00"}))


def test_the_put_events_file_matches_the_events():
    raw = load_json("ledger/shp_1042_events.json")["events"]
    put = load_json("ledger/put_events_shp_1042.json")
    assert [(p["Source"], p["DetailType"], json.loads(p["Detail"])) for p in put] == \
        [(e["source"], e["detail-type"], e["detail"]) for e in raw]


# ---- the module-6 links: day 26's paid bills and day 13's debit notes ----------------------------

def later(detail_type, detail):
    return Event.from_eventbridge({"id": "eb-" + detail["event_id"], "source": "truemargin",
                                   "detail-type": detail_type, "detail": detail})


BWF_PAID = {"event_id": "pay:PR-2026-12-30:BWF-INV-26-4471", "bill_ref": "BWF-INV-26-4471", "supplier_code": "BWF",
            "currency": "USD", "amount": "4485.00", "paid_on": "2026-12-30"}
NOTE = {"note_number": "DN-2026-0001", "supplier_code": "FSLY", "shipment_ref": "SHP-1042", "currency": "USD",
        "amount": "110.00"}
APPLIED = {"event_id": "DN-2026-0001:applied:PO-1044", **NOTE, "from_po_number": "PO-1042", "po_number": "PO-1044",
           "applied_on": "2027-01-12"}
REJECTED = {"event_id": "DN-2026-0001:rejected", **NOTE, "po_number": "PO-1042", "rejected_on": "2027-01-05",
            "reason": "Supplier says all 100 left the factory"}
NEXT_PO = {"event_id": "bl:BWFSZX27010411", "shipment_ref": "SHP-1044", "bl_number": "BWFSZX27010411",
           "on_board_date": "2027-01-10",
           "pos": [{"po_number": "PO-1044", "supplier_code": "FSLY", "currency": "USD", "goods_value": "9000.00",
                    "deposit": "0.00"}]}


def test_a_paid_freight_bill_clears_what_is_owed_the_forwarder():
    j = journal()
    j.post(later("Supplier Bill Paid", BWF_PAID))
    assert lines_of(j.entries[-1]) == [("2000", D, usd("4485.00")), ("1000", C, usd("4485.00"))]
    assert bal(j, "2000", supplier_code="BWF") == usd("0.00")


def test_a_bill_paid_before_it_is_booked_waits_and_a_foreign_currency_bill_is_refused():
    with pytest.raises(posting.NotReady, match="isn't booked yet"):
        journal(7).post(later("Supplier Bill Paid", BWF_PAID))
    with pytest.raises(ledger.Invalid, match="bills are paid in USD"):
        journal().post(later("Supplier Bill Paid", BWF_PAID | {"currency": "CNY"}))


def test_a_rejected_claim_puts_the_short_lamps_cost_back_on_the_lamps_that_came():
    j = journal()
    j.post(later("Supplier Claim Rejected", REJECTED))
    assert lines_of(j.entries[-1]) == [("1310", D, usd("110.00")), ("1320", C, usd("110.00"))]
    assert bal(j, "1320") == usd("0.00")
    with pytest.raises(posting.NotReady, match="claimed on the books"):
        j.post(later("Supplier Credit Applied", APPLIED))                     # nothing left to apply


def test_a_credit_comes_off_the_next_po_once_that_po_is_owed():
    j = journal()
    with pytest.raises(posting.NotReady, match="PO-1044"):
        j.post(later("Supplier Credit Applied", APPLIED))                     # PO-1044 isn't loaded yet
    j.post(later("Loaded On Board", NEXT_PO))
    j.post(later("Supplier Credit Applied", APPLIED))
    e = j.entries[-1]
    assert lines_of(e) == [("2000", D, usd("110.00")), ("1320", C, usd("110.00"))]
    assert [(ln.po_number, ln.supplier_code) for ln in e.lines] == [("PO-1044", "FSLY"), ("PO-1042", "FSLY")]
    assert bal(j, "1320") == usd("0.00")
    assert facts(j.entries).foreign("2000", po_number="PO-1044") == usd("8890.00")


def test_a_credit_waits_for_the_receipt_that_books_the_claim():
    j = journal(6)
    j.post(later("Loaded On Board", NEXT_PO))
    with pytest.raises(posting.NotReady, match="claimed on the books"):
        j.post(later("Supplier Credit Applied", APPLIED))
