"""Day 20: the daily summary journal, its names, and telling our journal from a look-alike."""
import json
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from truemargin import books_sync as bs
from truemargin.books_sync import AccountMap, LedgerLine

DEC28 = date(2026, 12, 28)
ACCOUNTS = {
    "1310": AccountMap("1310", "39", "Inventory Asset"),
    "2000": AccountMap("2000", "33", "Accounts Payable (A/P)", needs_vendor=True),
    "2010": AccountMap("2010", "33", "Accounts Payable (A/P)", needs_vendor=True),
    "2100": AccountMap("2100", "41", "Accrued Freight"),
    "5010": AccountMap("5010", "88", "Landed Cost Variance"),
    "4010": AccountMap("4010", "86", "Discounts and Refunds"),
    "4020": AccountMap("4020", "86", "Discounts and Refunds"),
    "1100": AccountMap("1100", "36", "Shopify Payouts Clearing"),
}
VENDORS = {"BWF": "58", "FSLY": "56", "DGBW": "57"}


def dec28_lines():
    """Bluewater's final bill (entry 9) and the true-up (entry 13), as the ledger holds them."""
    return [
        LedgerLine(9, DEC28, "2100", "debit", 420000, "BWF"),
        LedgerLine(9, DEC28, "1310", "debit", 28500, "BWF"),
        LedgerLine(9, DEC28, "2000", "credit", 448500, "BWF"),
        LedgerLine(13, DEC28, "5010", "debit", 309),
        LedgerLine(13, DEC28, "1310", "credit", 309),
        LedgerLine(13, DEC28, "5010", "debit", 93),
        LedgerLine(13, DEC28, "1310", "credit", 93),
    ]


def test_the_dec_28_summary_nets_inventory_and_names_the_vendor():
    j = bs.summarize(dec28_lines(), DEC28, 1, ACCOUNTS, VENDORS)
    got = [(ln.qbo_account_id, ln.posting_type, ln.amount_minor, ln.vendor_id) for ln in j.lines]
    assert got == [("33", "Credit", 448500, "58"), ("39", "Debit", 28098, None), ("41", "Debit", 420000, None),
                   ("88", "Debit", 402, None)]
    assert j.total_minor == 448500
    assert j.entry_ids == (9, 13)
    assert j.doc_number == "TM-20261228-01"


def test_two_of_our_accounts_on_one_of_theirs_become_one_line():
    lines = [LedgerLine(1, DEC28, "4010", "debit", 4470), LedgerLine(1, DEC28, "4020", "debit", 6900),
             LedgerLine(1, DEC28, "1100", "credit", 11370)]
    j = bs.summarize(lines, DEC28, 1, ACCOUNTS, VENDORS)
    assert [(ln.qbo_account_id, ln.amount_minor, ln.accounts) for ln in j.lines] == \
        [("36", 11370, ("1100",)), ("86", 11370, ("4010", "4020"))]


def test_payables_split_per_vendor_and_the_yuan_account_joins_the_usd_one():
    lines = [LedgerLine(1, DEC28, "1310", "debit", 30000), LedgerLine(1, DEC28, "2000", "credit", 10000, "FSLY"),
             LedgerLine(1, DEC28, "2010", "credit", 20000, "DGBW")]
    j = bs.summarize(lines, DEC28, 1, ACCOUNTS, VENDORS)
    assert [(ln.qbo_account_id, ln.vendor_id, ln.amount_minor) for ln in j.lines] == \
        [("33", "56", 10000), ("33", "57", 20000), ("39", None, 30000)]


def test_a_day_that_nets_to_zero_sends_nothing():
    lines = [LedgerLine(1, DEC28, "1310", "debit", 500), LedgerLine(1, DEC28, "5010", "credit", 500),
             LedgerLine(2, DEC28, "5010", "debit", 500), LedgerLine(2, DEC28, "1310", "credit", 500)]
    assert bs.summarize(lines, DEC28, 1, ACCOUNTS, VENDORS) is None


def test_every_gap_in_the_mapping_is_named_at_once():
    lines = [LedgerLine(1, DEC28, "6100", "debit", 500), LedgerLine(1, DEC28, "6200", "credit", 500)]
    with pytest.raises(bs.NotMapped) as e:
        bs.summarize(lines, DEC28, 1, ACCOUNTS, VENDORS)
    assert e.value.codes == ["6100", "6200"]


def test_a_payable_needs_a_known_vendor():
    with pytest.raises(bs.NotMapped) as e:
        bs.summarize([LedgerLine(1, DEC28, "1310", "debit", 500), LedgerLine(1, DEC28, "2000", "credit", 500, "KCB")],
                     DEC28, 1, ACCOUNTS, VENDORS)
    assert e.value.what == "vendor" and e.value.codes == ["KCB"]
    with pytest.raises(bs.NotMapped):
        bs.summarize([LedgerLine(7, DEC28, "1310", "debit", 500), LedgerLine(7, DEC28, "2000", "credit", 500)],
                     DEC28, 1, ACCOUNTS, VENDORS)


def test_lines_from_other_days_are_left_out():
    lines = dec28_lines() + [LedgerLine(20, date(2026, 12, 29), "1310", "debit", 100)]
    assert bs.summarize(lines, DEC28, 1, ACCOUNTS, VENDORS).entry_ids == (9, 13)


def test_names_fit_quickbooks_limits_and_the_requestid_is_stable():
    j = bs.summarize(dec28_lines(), DEC28, 2, ACCOUNTS, VENDORS)
    assert j.doc_number == "TM-20261228-02" and len(j.doc_number) <= 21
    h = bs.payload_hash(j.payload())
    rid = bs.request_id(j.doc_number, h)
    assert len(rid) <= 50 and rid == bs.request_id(j.doc_number, bs.payload_hash(j.payload()))
    assert rid != bs.request_id("TM-20261228-03", h)
    with pytest.raises(ValueError):
        bs.doc_number(DEC28, 100)
    assert bs.valid_doc_number("TM-20261228-02")
    assert not bs.valid_doc_number("TM-20261228-02' or '1'='1")


def test_the_payload_round_trips():
    j = bs.summarize(dec28_lines(), DEC28, 1, ACCOUNTS, VENDORS)
    assert bs.Journal.from_payload(json.loads(json.dumps(j.payload()))) == j


def test_the_body_is_a_journal_entry_with_decimal_amounts():
    j = bs.summarize(dec28_lines(), DEC28, 1, ACCOUNTS, VENDORS)
    raw = bs.dumps(bs.body(j, "truemargin-tm-20261228-01-abc"))
    b = json.loads(raw, parse_float=Decimal)
    assert b["TxnDate"] == "2026-12-28" and b["DocNumber"] == "TM-20261228-01"
    assert "truemargin-tm-20261228-01-abc" in b["PrivateNote"] and "entries 9, 13" in b["PrivateNote"]
    ap = b["Line"][0]
    assert ap["Amount"] == Decimal("4485.00") and b"4485.00" in raw
    assert ap["JournalEntryLineDetail"]["Entity"] == {"Type": "Vendor", "EntityRef": {"value": "58"}}
    assert ap["JournalEntryLineDetail"]["PostingType"] == "Credit"
    assert b["Line"][3]["Amount"] == Decimal("4.02") and b["Line"][3]["Description"] == "TrueMargin 5010"


def test_a_journal_is_ours_only_with_our_requestid_date_and_total():
    j = bs.summarize(dec28_lines(), DEC28, 1, ACCOUNTS, VENDORS)
    rid = "truemargin-tm-20261228-01-abc"
    mine = {"Id": "1482", "TxnDate": "2026-12-28", "TotalAmt": Decimal("4485.00"), "PrivateNote": f"x {rid} y"}
    typed = {"Id": "1477", "TxnDate": "2026-12-28", "TotalAmt": Decimal("285.00"), "PrivateNote": "by hand"}
    f = bs.judge([mine, typed], j, rid)
    assert f.one == mine and f.others == [typed]
    assert bs.judge([{**mine, "TotalAmt": Decimal("4484.00")}], j, rid).one is None
    assert bs.judge([mine, {**mine, "Id": "1483"}], j, rid).one is None      # two: a person decides


@settings(max_examples=150, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(sorted(ACCOUNTS)), st.integers(1, 10**7)), min_size=1, max_size=12))
def test_any_balanced_day_summarizes_to_a_balanced_journal(debits):
    lines, n = [], 0
    for code, amt in debits:
        n += 1
        vendor = "FSLY" if ACCOUNTS[code].needs_vendor else None
        lines.append(LedgerLine(n, DEC28, code, "debit", amt, vendor))
        lines.append(LedgerLine(n, DEC28, "1310", "credit", amt))
    j = bs.summarize(lines, DEC28, 1, ACCOUNTS, VENDORS)
    if j is None:
        return
    d = sum(ln.amount_minor for ln in j.lines if ln.posting_type == "Debit")
    c = sum(ln.amount_minor for ln in j.lines if ln.posting_type == "Credit")
    assert d == c == j.total_minor > 0
    assert all(ln.amount_minor > 0 for ln in j.lines)
