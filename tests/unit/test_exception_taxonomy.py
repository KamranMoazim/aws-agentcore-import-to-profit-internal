"""Day 21: every check any stage can raise has an owner, an SLA and a definition of resolved."""
import re
from pathlib import Path

import pytest

from truemargin.exceptions import taxonomy

ROOT = Path(__file__).resolve().parents[2]
# Codes raised outside a Check("code", ...) call or a ("code", "severity") tuple: the booking
# comparisons, the normalize Lambda's summary, and the document rows the pipeline gave up on.
INDIRECT = {"booked_packages_differ", "booked_weight_differs", "booked_volume_differs", "no_blueprint_match",
            "unknown_blueprint", "more_than_one_document_in_file", "duplicate_invoice_number",
            "extraction_failed", "document_error", "item_not_confirmed"}


def check_codes_in_code() -> set[str]:
    found = set()
    for folder in ("truemargin", "db", "lambdas"):
        for p in (ROOT / folder).rglob("*.py"):
            if "exceptions" in p.parts:
                continue
            text = p.read_text()
            found |= set(re.findall(r'Check\(\s*"(\w+)"', text))
            # checks built in a loop over ("code", "severity", ...) tuples
            found |= set(re.findall(r'\(\s*"(\w+)",\s*"(?:error|warning)"', text))
    return found


def test_the_scan_finds_the_checks_of_days_2_and_3():
    codes = check_codes_in_code()
    assert {"carton_math", "invoiced_vs_packed", "bank_details_changed", "price_differs", "total_gross_weight"} <= codes
    assert len(codes) >= 40


def test_every_check_in_the_code_maps_to_a_named_type():
    unmapped = sorted(c for c in check_codes_in_code() | INDIRECT
                      if c not in taxonomy.NOT_EXCEPTIONS and c not in taxonomy.BY_SOURCE)
    assert unmapped == []


def test_each_check_belongs_to_one_type():
    seen = {}
    for t in taxonomy.TYPES:
        for s in t.sources:
            assert s not in seen, f"{s} is in {seen[s]} and {t.code}"
            seen[s] = t.code


def test_an_unknown_check_lands_with_ops_instead_of_nowhere():
    t = taxonomy.for_check("something_day_31_adds")
    assert t.code == "unclassified" and t.owner == "ops"


def test_a_state_is_not_an_exception():
    assert taxonomy.for_check("waiting_for_packing_list") is None


def test_warnings_raise_only_where_they_still_ask_for_action():
    assert taxonomy.for_check("low_confidence", "warning") is None
    assert taxonomy.for_check("named_place_differs", "warning") is None
    assert taxonomy.for_check("booked_volume_differs", "warning").code == "booking_vs_load"
    assert taxonomy.for_check("carton_math", "error").code == "packing_list_errors"


@pytest.mark.parametrize("t", taxonomy.TYPES, ids=lambda t: t.code)
def test_every_type_is_complete(t):
    assert t.owner in taxonomy.ROLES
    assert t.severity in taxonomy.SEVERITIES
    assert t.stage in taxonomy.STAGES
    assert 0 < t.sla_hours <= 40
    assert t.resolved_means.endswith(".")
    assert t.resolutions and all(r in taxonomy.RESOLUTIONS for r in t.resolutions)


def test_every_planned_stage_from_day_2_to_day_20_has_a_type():
    days = {t.day for t in taxonomy.TYPES}
    assert {2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 15, 17, 18, 19, 20} <= days


def test_money_and_compliance_decisions_belong_to_the_controller():
    for code in ("vendor_bank_change", "duty_vs_estimate", "posting_refused", "margin_moved"):
        assert taxonomy.BY_CODE[code].owner == "controller"


def test_a_bank_change_closes_only_by_call_back_or_as_fraud():
    t = taxonomy.BY_CODE["vendor_bank_change"]
    assert set(t.resolutions) == {"verified_by_callback", "rejected_as_fraud"}
    assert t.sla_hours <= 4 and t.severity == "high"


def test_nobody_can_dismiss_money_out_of_the_queue():
    # a variance that costs money never closes as "no action needed"
    for code in ("invoice_vs_po", "invoice_vs_packing_list", "match.quantity_short", "match.price",
                 "match.billed_over_order", "match.not_on_po", "demurrage_incurred", "detention_incurred",
                 "duty_vs_estimate", "freight_vs_accrual", "vendor_bank_change"):
        assert "no_action_needed" not in taxonomy.BY_CODE[code].resolutions


def test_missing_fields_names_what_the_resolution_needs():
    assert taxonomy.missing_fields("debit_note", {"amount_minor": 11000}) == ["debit_note_ref", "currency"]
    assert taxonomy.missing_fields("debit_note", {"debit_note_ref": "DN-1", "amount_minor": 11000,
                                                  "currency": "USD"}) == []
    assert taxonomy.missing_fields("made_up", {}) == ["unknown resolution 'made_up'"]


def test_every_type_the_code_raises_by_name_is_in_the_taxonomy():
    """Types raised directly (not through a check) must be here too, or they'd be decided as unclassified."""
    root = Path(__file__).resolve().parents[2]
    raised = set()
    for f in [*root.glob("db/*.py"), *root.glob("lambdas/*/handler.py")]:
        raised |= set(re.findall(r'type_="([a-z_.]+)"', f.read_text()))
    assert raised >= {"inventory.oversold", "inventory.true_up_refused"}
    assert raised <= set(taxonomy.BY_CODE)
