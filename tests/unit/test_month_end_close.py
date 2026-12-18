"""Day 30: the month-end close checklist on the running example. November: SHP-1042 on the water,
CNY still owed. December: received, sold, freight billed and trued up; a free-time charge not yet
billed, a Keystone payment released with no ledger entry, a Bluewater bill approved and not released.
The books are replayed through the real posting rules (tests/support/close_example.py)."""
import dataclasses
import re
from datetime import date

import pytest

from tests.conftest import ROOT
from tests.support import close_example as ce
from tests.support import evidence_example as ee
from truemargin.evidence import chain, close
from truemargin.ledger import Entry, Line, Side
from truemargin.money import Money

INTACT = chain.verify(ee.records()).as_dict()


def run(until, **kw):
    c = ce.inputs(until, chain=kw.pop("chain", INTACT), **kw)
    return close.run(c), c


def usd(s):
    return Money.of(s, "USD")


def test_every_checklist_item_names_a_test_that_exists():
    tests = "\n".join(p.read_text() for p in (ROOT / "tests").rglob("test_*.py"))
    for item in close.CHECKLIST:
        assert re.search(rf"def {item['test']}\(", tests), item["test"]
        assert item["auditor_asks"] and item["uses"]
    assert [i["key"] for i in close.CHECKLIST] == ["goods_in_transit", "accruals", "fx_revaluation", "inventory",
                                                   "true_ups_and_margin", "debit_notes", "payments", "decision_log"]


def test_goods_on_the_water_at_month_end_are_ours_and_in_1300():
    rep, _ = run(ce.NOV)
    git = rep.item("goods_in_transit")
    assert git.status == close.OK
    rows = {r["shipment"]: r for r in git.figures["shipments"]}
    assert rows["SHP-1042"]["state"] == "in transit, ours" and rows["SHP-1042"]["titlePassed"] == "2026-10-28"
    assert rows["SHP-1042"]["goodsInTransit"] == "$29,958.45"
    assert rows["SHP-1044"]["state"] == "not ours yet" and rows["SHP-1044"]["goodsInTransit"] == "$0.00"


def test_goods_booked_before_title_passed_are_sent_back_to_next_month():
    rep, c = run(ce.NOV)
    early = [dataclasses.replace(s, on_board=date(2026, 12, 2)) if s.ref == "SHP-1042" else s for s in c.shipments]
    git = close.goods_in_transit(dataclasses.replace(c, shipments=early))
    assert git.status == close.FIX and "before title passed" in git.findings[0]


def test_received_goods_left_in_transit_are_caught():
    _, c = run(ce.DEC)
    stuck = Entry("test:stuck", date(2026, 12, 20), "left in transit",
                  (Line("1300", Side.DEBIT, usd("50.00"), shipment_ref="SHP-1042"),
                   Line("2000", Side.CREDIT, usd("50.00"))))
    git = close.goods_in_transit(dataclasses.replace(c, entries=c.entries + [stuck]))
    assert git.status == close.FIX and "still in 1300" in git.findings[0]


def test_free_time_the_terminal_recorded_but_nobody_billed_is_accrued():
    rep, _ = run(ce.DEC)
    acc = rep.item("accruals")
    assert acc.status == close.FIX
    assert acc.findings == ["SHP-1042: accrue $550.00 free time on ONEU7039187: 2 days demurrage $300.00 and 2 days "
                            "detention $250.00 by the terminal's dates, box back 2026-12-16, billed 2027-01-08"]
    row = next(r for r in acc.figures["shipments"] if r["shipment"] == "SHP-1042")
    assert row["accruedFreight2100"] == "$0.00" and row["freeTimeOwedMinor"] == 55000


def test_freight_and_duty_accrued_before_the_bills_are_the_november_accrual():
    rep, _ = run(ce.NOV)
    acc = rep.item("accruals")
    assert acc.status == close.OK and acc.summary == "$4,200.00 accrued at month end"
    row = next(r for r in acc.figures["shipments"] if r["shipment"] == "SHP-1042")
    assert (row["accruedFreight2100"], row["accruedDuty2110"]) == ("$4,200.00", "$0.00")      # 7501 cleared 2110 Nov 27


def test_an_accrual_nobody_billed_for_two_months_is_a_note_to_chase():
    _, c = run(ce.NOV)
    acc = close.accruals(dataclasses.replace(c, month_end=date(2026, 12, 31), free_time=[]))
    assert acc.status == close.NOTE and "still not billed; chase it" in acc.findings[0]


def test_the_open_yuan_payable_is_revalued_at_the_november_rate():
    rep, _ = run(ce.NOV)
    fxi = rep.item("fx_revaluation")
    assert fxi.status == close.OK and fxi.figures["posted"]
    assert (fxi.figures["rate"], fxi.figures["rateDate"]) == ("7.149", "2026-11-30")
    assert fxi.summary.startswith("CNY 31,010.00 owed")


def test_a_missing_revaluation_is_caught_with_the_entry_to_post():
    rep, _ = run(ce.NOV, revalue=(ce.OCT,))
    fxi = rep.item("fx_revaluation")
    assert fxi.status == close.FIX and fxi.findings[0].startswith("post fx:reval:2010:2026-11")
    gain = {(ln["account"], ln["side"]): ln["usd"] for ln in fxi.figures["entry"]}
    assert gain[("7010", "credit")] == "16.44"                                                  # day 18's November gain


def test_once_the_yuan_is_paid_there_is_nothing_to_revalue():
    rep, _ = run(ce.DEC)
    assert rep.item("fx_revaluation").summary == "no yuan owed at month end"


def test_the_stock_book_ties_to_1310_and_the_count_matches():
    rep, _ = run(ce.DEC)
    inv = rep.item("inventory")
    assert inv.status == close.OK
    assert inv.summary == "4 SKUs, stock book $29,622.86 against 1310 $29,622.86, 3 units in damage bins counted apart"


def test_a_count_short_of_the_book_is_caught():
    _, c = run(ce.DEC)
    short = [dataclasses.replace(s, on_hand=s.on_hand - 1) if s.sku == c.stock[0].sku and s.on_hand else s
             for s in c.stock]
    inv = close.inventory(dataclasses.replace(c, stock=short))
    assert inv.status == close.FIX and "-1 units" in inv.findings[0]


def test_no_order_is_final_while_its_shipment_still_has_costs_to_come():
    rep, _ = run(ce.DEC)
    tu = rep.item("true_ups_and_margin")
    assert tu.status == close.FIX
    assert tu.figures["trueUps"] == [{"bill": "BWF-INV-26-4471", "shipment": "SHP-1042", "variance": "$285.00",
                                      "toCogs": "$4.02", "toInventory": "$280.98", "posted5010": "$4.02"}]
    assert tu.findings == ["5 order(s) of SHP-1042 show a final margin (#1001, #1002, #1003, #1004, #1005), but "
                           "SHP-1042 still has $550.00 of costs to come; report them as estimated"]


def test_a_true_up_that_was_not_posted_is_caught():
    _, c = run(ce.DEC)
    without = [e for e in c.entries if e.source_ref != ce.BILL or not e.key.startswith("trueup")]
    tu = close.true_ups_and_margin(dataclasses.replace(c, entries=without))
    assert tu.status == close.FIX and "$4.02 of the $285.00 belongs to units already sold, $0.00 is on 5010" in tu.findings[0]


def test_approved_debit_notes_are_the_1320_receivable():
    rep, c = run(ce.DEC)
    dn = rep.item("debit_notes")
    assert dn.status == close.NOTE and dn.summary == "1 open debit note(s), $110.00 receivable; 1320 is $110.00"
    pending = [dataclasses.replace(c.debit_notes[0], status="pending_decision")]
    off = close.debit_notes(dataclasses.replace(c, debit_notes=pending))
    assert off.status == close.FIX and off.findings[0].startswith("1320 is $110.00 but approved")
    assert "not a receivable until a person approves it" in off.findings[1]


def test_a_released_payment_with_no_ledger_entry_stops_the_close():
    rep, _ = run(ce.DEC)
    pay = rep.item("payments")
    assert pay.status == close.FIX
    assert pay.findings == [
        "BILL/KEYSTONE/KCB2611274: released to KEYSTONE on 2026-12-09 but not in the books "
        "(no entry event:truemargin:PR-2026-12-07:BILL/KEYSTONE/KCB2611274); "
        "post the payment before closing",
        "BILL/BLUEWATER/BWFINV264471: approved 2026-12-30, not released by month end: still owed, stays in accounts payable"]
    assert pay.summary == "5 released, 1 approved and waiting for the bank"


def test_the_payments_of_november_are_all_in_the_books():
    rep, _ = run(ce.NOV)
    assert rep.item("payments").status == close.OK


def test_an_unchecked_or_broken_decision_log_stops_the_close():
    assert close.run(ce.inputs(ce.NOV)).item("decision_log").status == close.FIX
    rs = ee.records()
    broken = chain.verify(rs[:5] + rs[6:]).as_dict()
    log = close.run(ce.inputs(ce.NOV, chain=broken)).item("decision_log")
    assert log.status == close.FIX and log.findings[0].startswith("record 7: record_missing")
    assert close.run(ce.inputs(ce.NOV, chain=INTACT)).item("decision_log").summary.startswith("9 records, chain intact")


def test_november_closes_and_december_does_not_until_three_things_are_fixed():
    nov, _ = run(ce.NOV)
    dec, _ = run(ce.DEC)
    assert nov.ready
    assert not dec.ready
    assert [i.key for i in dec.items if i.status == close.FIX] == ["accruals", "true_ups_and_margin", "payments"]


def test_december_is_ready_once_the_fixes_are_posted():
    _, c = run(ce.DEC)
    accrue = Entry("manual:accrue:ONEU7039187", date(2026, 12, 31), "Accrue free time on ONEU7039187",
                   (Line("5010", Side.DEBIT, usd("550.00"), shipment_ref="SHP-1042"),
                    Line("2100", Side.CREDIT, usd("550.00"), shipment_ref="SHP-1042")))
    paid = Entry("manual:pay:KCB-2611274", date(2026, 12, 9), "Keystone duty bill paid",
                 (Line("2000", Side.DEBIT, usd("5722.18")), Line("1000", Side.CREDIT, usd("5722.18"))))
    pays = [dataclasses.replace(p, ledger_key=paid.key) if "KEYSTONE" in p.source_ref else p for p in c.payments]
    margins = [dataclasses.replace(m, kind="estimated") for m in c.margins]
    rep = close.run(dataclasses.replace(c, entries=c.entries + [accrue, paid], payments=pays, margins=margins))
    assert rep.ready, [(i.key, i.findings) for i in rep.items if i.status == close.FIX]
    assert {i.key: i.status for i in rep.items}["payments"] == close.NOTE          # Bluewater still waits for the bank


@pytest.mark.parametrize("key", [c["key"] for c in close.CHECKLIST])
def test_each_item_says_which_file_it_is_in_the_pack(key):
    item = close.BY_KEY[key]
    assert re.fullmatch(r"(close/0[1-7]-[a-z-]+|chain/chain-check)\.json", item["file"])


def test_an_item_the_system_could_not_read_is_never_ok_and_blocks_the_close():
    _, c = run(ce.NOV)
    rep = close.run(dataclasses.replace(c, not_checked=("goods_in_transit",)))
    git = rep.item("goods_in_transit")
    assert git.status == close.NOT_CHECKED and "check it by hand" in git.findings[0]
    assert not rep.ready and rep.as_dict()["items"][0]["status"] == "not checked"
