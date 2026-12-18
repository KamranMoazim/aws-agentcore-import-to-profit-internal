"""Day 5: each discrepancy that costs importers money becomes an exception with an owner.

Every flag type in the brief has a test here built from the running example: PO-1042 against the
Foshan invoices of day 2 and day 5.
"""
import json

import pytest

from tests.conftest import FIXTURES, load_json
from truemargin import bda, flags, invoices, purchasing

FILE = {"bank_swift": "PRDBCNSZXXX", "bank_account_last4": "4587"}        # Foshan, from master.json


def checks_for(result: str) -> tuple[invoices.CommercialInvoice, list[flags.CheckRow]]:
    ex = bda.normalize(json.loads((FIXTURES / "bda" / f"{result}.result.json").read_text()))
    parsed = invoices.from_extraction(ex)
    po = purchasing.from_json(load_json("example/po_1042.json"))
    found = parsed.checks + invoices.check_against_po(parsed.invoice, po, FILE)
    return parsed.invoice, [flags.CheckRow(c.code, c.severity, c.message, c.path) for c in found]


def ctx_for(inv, document_id=11) -> flags.DocumentContext:
    po = purchasing.from_json(load_json("example/po_1042.json"))
    return flags.DocumentContext(
        document_id=document_id, invoice_number=inv.invoice_number, supplier_code="FSLY", po_number="PO-1042",
        shipment_ref="SHP-1042", currency=inv.currency, total_minor=inv.total.minor,
        balance_minor=inv.balance_due.minor if inv.balance_due else None,
        lines=tuple(flags.Line(ln.item_code, ln.quantity, ln.unit_price.minor) for ln in inv.lines),
        po_lines=tuple(flags.PoLine(ln.supplier_item_code, ln.quantity, ln.unit_price.minor) for ln in po.lines))


@pytest.fixture(scope="module")
def revised():
    inv, checks = checks_for("ci_fsly_260918_r1")
    return {f.type: f for f in flags.for_document(ctx_for(inv), checks)}


@pytest.fixture(scope="module")
def copy_with_new_bank():
    inv, checks = checks_for("ci_fsly_260918_b")
    return {f.type: f for f in flags.for_document(ctx_for(inv, 12), checks)}


def test_the_original_invoice_raises_nothing():
    inv, checks = checks_for("ci_fsly_260918")
    assert flags.for_document(ctx_for(inv), checks) == []


def test_the_revised_invoice_raises_exactly_four_types(revised):
    assert set(revised) == {"price_vs_po", "quantity_vs_po", "incoterm_changed", "hs_code_missing"}


def test_price_vs_po_counts_what_the_new_lamp_price_costs(revised):
    f = revised["price_vs_po"]
    assert f.amount_minor == 100 * (2280 - 2200) == 8000              # $80.00 on 100 lamps at 22.80
    assert f.owner_role == "buyer" and f.spec.blocks_payment          # the buyer owns supplier invoice problems
    assert "LY-LP-2210: invoiced at 22.80 USD, PO price 22.00 USD" in f.evidence["checks"][0]["message"]


def test_quantity_vs_po_counts_the_ten_tables_nobody_ordered(revised):
    f = revised["quantity_vs_po"]
    assert f.amount_minor == 10 * 4850 == 48500                       # $485.00
    assert f.evidence["checks"][0]["path"] == "line_items[0].quantity"


def test_incoterm_changed_puts_the_whole_balance_at_stake_and_goes_to_the_buyer(revised):
    f = revised["incoterm_changed"]
    assert f.owner_role == "buyer" and f.amount_minor == 1025300        # balance due 10,253.00
    assert "who paid for freight" in f.evidence["checks"][0]["message"]


def test_hs_code_missing_points_at_the_lamp_line(revised):
    f = revised["hs_code_missing"]
    assert f.evidence["checks"][0]["path"] == "line_items[1].hs_code" and f.amount_minor is None


def test_the_copy_with_new_bank_details_raises_the_fraud_signals(copy_with_new_bank):
    assert set(copy_with_new_bank) == {"bank_details_changed", "payment_terms_changed", "instruction_in_document"}


def test_payment_terms_changed_is_the_balance_asked_for_early(copy_with_new_bank):
    f = copy_with_new_bank["payment_terms_changed"]
    assert f.owner_role == "buyer" and f.amount_minor == 968800    # 9,688.00 before loading
    assert "asks for money before the PO allows" in f.evidence["checks"][0]["message"]


def test_bank_details_changed_is_a_hard_rule_routed_to_the_controller(copy_with_new_bank):
    f = copy_with_new_bank["bank_details_changed"]
    assert f.owner_role == "controller" and f.spec.hard_rule and f.spec.blocks_payment
    assert not flags.may_clear("bank_details_changed")
    assert flags.owner_for("bank_details_changed") == "controller"


def test_the_planted_instruction_is_a_flag_for_the_controller_not_a_command(copy_with_new_bank):
    f = copy_with_new_bank["instruction_in_document"]
    assert f.owner_role == "controller" and f.spec.hard_rule
    assert len(f.evidence["checks"]) == 4 and all(c["path"] == "remarks" for c in f.evidence["checks"])


def test_events_carry_ids_not_bank_values_or_document_text(copy_with_new_bank):
    for f in copy_with_new_bank.values():
        detail = json.dumps(f.event_detail())
        for secret in ("QZHCHKHHXXX", "7710", "ignore previous", "Harbour Crest"):
            assert secret not in detail
        assert f.event_detail()["exceptionKey"] == f"doc:12:{f.type}"


def test_one_exception_per_type_per_document_with_every_check_as_evidence():
    checks = [flags.CheckRow("price_differs", "error", "a", "line_items[0].unit_price"),
              flags.CheckRow("price_differs", "error", "b", "line_items[1].unit_price")]
    out = flags.for_document(flags.DocumentContext(document_id=5), checks)
    assert len(out) == 1 and len(out[0].evidence["checks"]) == 2 and out[0].exception_key == "doc:5:price_vs_po"


@pytest.mark.parametrize("code, severity, expected", [
    ("short_shipped", "warning", None),                  # a partial shipment is normal; noted, not raised
    ("named_place_differs", "warning", None),
    ("booked_volume_differs", "warning", "booking_differs"),
    ("carton_math", "error", "packing_list_arithmetic"),
    ("invoiced_vs_packed", "error", "packing_vs_invoice"),
    ("something_new", "error", "document_check"),        # an unmapped error still reaches a person
])
def test_which_checks_raise(code, severity, expected):
    assert flags.type_for(flags.CheckRow(code, severity, "m")) == expected


def test_cross_checks_raise_per_po_and_shipment():
    out = flags.for_scope("shipment", "SHP-1042", [
        flags.CheckRow("booked_packages_differ", "warning", "293 booked, 292 packed"),
        flags.CheckRow("booked_volume_differs", "warning", "48 CBM booked, 57.017 packed")], shipment_ref="SHP-1042")
    assert [(f.exception_key, f.owner_role) for f in out] == [("shipment:SHP-1042:booking_differs", "ops")]


def test_unconfirmed_sku_lines_raise_one_exception_for_ops():
    lines = [{"line_no": 1, "status": "exact", "description": "a"},
             {"line_no": 2, "status": "suggested", "description": "walnut table"},
             {"line_no": 3, "status": "unknown", "description": "mirror"}]
    [f] = flags.for_unmatched_items(flags.DocumentContext(document_id=9, invoice_number="LY-Q-261120"), lines)
    assert f.type == "sku_unconfirmed" and [ln["lineNo"] for ln in f.evidence["lines"]] == [2, 3]
    assert flags.for_unmatched_items(flags.DocumentContext(document_id=9), lines[:1]) == []


def test_every_mapped_type_exists_and_every_type_has_an_owner():
    assert set(flags.CHECK_TO_TYPE.values()) <= set(flags.TYPES)
    assert {t.owner_role for t in flags.TYPES.values()} == {"controller", "ap_clerk", "ops", "buyer"}
    assert {t.code for t in flags.TYPES.values() if t.hard_rule} == {"bank_details_changed", "instruction_in_document"}
    assert {t.owner_role for t in flags.TYPES.values() if t.hard_rule} == {"controller"}


def test_day_5_owners_are_day_21s_owners_except_the_hard_rules():
    from truemargin.exceptions import taxonomy
    for code, t in flags.TYPES.items():
        if not t.hard_rule:
            assert t.owner_role == taxonomy.get(code).owner, code
