import copy
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, strategies as st

from tests.conftest import load_json
from truemargin import bda, invoices, purchasing
from truemargin.money import Money


def parsed(name):
    return invoices.from_extraction(bda.normalize(load_json(f"bda/{name}.result.json")))


def po(name):
    return purchasing.from_json(load_json(f"example/{name}.json"))


def supplier(code):
    return next(s for s in load_json("example/master.json")["suppliers"] if s["code"] == code)


@pytest.mark.parametrize("text,code", [("USD", "USD"), ("US$", "USD"), ("RMB", "CNY"), ("¥", "CNY"),
                                       ("cny", "CNY"), ("EUR", "EUR"), ("dollars?", None), ("", None)])
def test_currency_words(text, code):
    assert invoices.parse_currency(text) == code


@pytest.mark.parametrize("text,value", [("13,840.00", "13840.00"), ("USD 13,840.00", "13840.00"),
                                        ("¥44,300.00", "44300.00"), ("2200", "2200")])
def test_amounts(text, value):
    assert invoices.parse_amount(text) == Decimal(value)


@pytest.mark.parametrize("text", ["1.234,50", "12,5", "1.2.3"])
def test_amounts_we_refuse_to_guess(text):
    with pytest.raises(ValueError):
        invoices.parse_amount(text)


@pytest.mark.parametrize("text,d", [("Oct. 18, 2026", date(2026, 10, 18)), ("2026/10/24", date(2026, 10, 24)),
                                    ("24 Oct 2026", date(2026, 10, 24)), ("2026-10-24", date(2026, 10, 24))])
def test_dates(text, d):
    assert invoices.parse_date(text) == d


def test_slash_dates_with_the_day_unclear_are_refused():
    with pytest.raises(ValueError):
        invoices.parse_date("03/10/2026")


@given(st.integers(min_value=0, max_value=10**9))
def test_quantity_round_trip(n):
    assert invoices.parse_quantity(f"{n:,} PCS") == n


def test_usd_invoice_matches_po_1042():
    p = parsed("ci_fsly_260918")
    assert p.checks == []
    inv = p.invoice
    assert inv.currency == "USD" and inv.total == Money.of("13840.00", "USD")
    assert inv.invoice_date == date(2026, 10, 18)
    assert inv.bank.account_last4 == "4587"
    assert invoices.check_against_po(inv, po("po_1042"), supplier("FSLY")) == []


def test_cny_invoice_reads_rmb_and_warns_about_the_named_place():
    p = parsed("ci_dgbw_bw261107")
    inv = p.invoice
    assert inv.currency == "CNY" and inv.total == Money.of("44300.00", "CNY")
    assert [c.code for c in p.checks] == ["low_confidence"]
    assert p.checks[0].severity == "warning"
    codes = [c.code for c in invoices.check_against_po(inv, po("po_1043"), supplier("DGBW"))]
    assert codes == ["named_place_differs"]


def _with(result, **changes):
    r = copy.deepcopy(result)
    for path, value in changes.items():
        node = r["inference_result"]
        keys = path.split("/")
        for k in keys[:-1]:
            node = node[int(k)] if k.isdigit() else node[k]
        node[keys[-1]] = value
    return invoices.from_extraction(bda.normalize(r))


def test_arithmetic_errors_are_caught():
    base = load_json("bda/ci_fsly_260918.result.json")
    p = _with(base, **{"line_items/0/amount": "11,460.00"})
    assert {"line_arithmetic", "total_arithmetic"} <= {c.code for c in p.checks}
    p = _with(base, balance_due="9,000.00")
    assert [c.code for c in p.checks] == ["deposit_balance"]


def test_differences_from_the_po():
    base = load_json("bda/ci_fsly_260918.result.json")
    order = po("po_1042")
    p = _with(base, **{"line_items/0/unit_price": "49.50", "line_items/0/amount": "11,880.00",
                       "total_amount": "14,080.00", "balance_due": "9,928.00"})
    assert [c.code for c in invoices.check_against_po(p.invoice, order)] == ["price_differs"]
    p = _with(base, incoterm="CIF")
    assert [c.code for c in invoices.check_against_po(p.invoice, order)] == ["incoterm_differs"]
    p = _with(base, **{"line_items/1/quantity": "90", "line_items/1/amount": "1,980.00",
                       "total_amount": "13,620.00", "balance_due": "9,468.00"})
    assert [c.code for c in invoices.check_against_po(p.invoice, order)] == ["short_shipped"]
    p = _with(base, **{"line_items/1/quantity": "120", "line_items/1/amount": "2,640.00",
                       "total_amount": "14,280.00", "balance_due": "10,128.00"})
    assert [c.code for c in invoices.check_against_po(p.invoice, order)] == ["over_shipped"]
    p = _with(base, currency="CNY")
    assert [c.code for c in invoices.check_against_po(p.invoice, order)] == ["currency_differs"]


def test_new_bank_details_stop_payment():
    base = load_json("bda/ci_fsly_260918.result.json")
    p = _with(base, **{"bank/swift_code": "HKBAHKHHXXX", "bank/account_number": "012-345678-001"})
    checks = invoices.check_against_po(p.invoice, po("po_1042"), supplier("FSLY"))
    assert [(c.code, c.severity) for c in checks] == [("bank_details_changed", "error")]


def test_unknown_currency_stops_parsing():
    p = _with(load_json("bda/ci_fsly_260918.result.json"), currency="Dollars of some kind")
    assert p.invoice is None and "unknown_currency" in [c.code for c in p.errors]
