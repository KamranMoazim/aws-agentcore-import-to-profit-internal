"""Who pays freight, insurance and duty, and where risk passes, for every Incoterms 2020 rule."""
import pytest

from truemargin import incoterms as inc
from truemargin.incoterms import Cost, Event, Party, TitleTransfer

S, B = Party.SELLER, Party.BUYER

#            term   freight  insurance  duty   risk passes
EXPECTED = [
    ("EXW", B, None, B, Event.AVAILABLE_AT_SELLER),
    ("FCA", B, None, B, Event.HANDED_TO_CARRIER),
    ("FAS", B, None, B, Event.ALONGSIDE_SHIP),
    ("FOB", B, None, B, Event.LOADED_ON_BOARD),
    ("CFR", S, None, B, Event.LOADED_ON_BOARD),
    ("CIF", S, S, B, Event.LOADED_ON_BOARD),
    ("CPT", S, None, B, Event.HANDED_TO_CARRIER),
    ("CIP", S, S, B, Event.HANDED_TO_CARRIER),
    ("DAP", S, None, B, Event.AT_DESTINATION),
    ("DPU", S, None, B, Event.UNLOADED_AT_DESTINATION),
    ("DDP", S, None, S, Event.AT_DESTINATION),
]


def test_all_eleven_rules_are_covered():
    assert sorted(inc.CODES) == sorted(code for code, *_ in EXPECTED)


@pytest.mark.parametrize("code,freight,insurance,duty,risk", EXPECTED)
def test_who_pays_freight_insurance_and_duty(code, freight, insurance, duty, risk):
    t = inc.get(code)
    assert t.pays(Cost.MAIN_CARRIAGE) is freight
    assert t.pays(Cost.INSURANCE) is insurance
    assert t.pays(Cost.IMPORT_CLEARANCE) is duty
    assert t.risk_passes is risk


def test_c_terms_have_two_critical_points():
    # The seller pays the freight but the buyer carries the risk at sea.
    for code in ("CFR", "CIF", "CPT", "CIP"):
        t = inc.get(code)
        assert t.pays(Cost.MAIN_CARRIAGE) is S
        assert t.risk_passes in (Event.LOADED_ON_BOARD, Event.HANDED_TO_CARRIER)


def test_insurance_cover_differs_between_cif_and_cip():
    assert "(C)" in inc.get("CIF").insurance_cover
    assert "(A)" in inc.get("CIP").insurance_cover


def test_fob_buyer_pays_freight_and_everything_after():
    assert inc.buyer_costs("FOB") == [Cost.MAIN_CARRIAGE, Cost.DESTINATION_UNLOADING,
                                      Cost.IMPORT_CLEARANCE, Cost.DESTINATION_DELIVERY]


def test_exw_leaves_export_clearance_and_loading_to_the_buyer():
    assert {Cost.EXPORT_CLEARANCE, Cost.LOADING_AT_ORIGIN} <= set(inc.buyer_costs("EXW"))


def test_only_dpu_seller_unloads():
    assert [c for c in inc.CODES if inc.get(c).pays(Cost.DESTINATION_UNLOADING) is S] == ["DPU"]


def test_us_customs_value_strips_freight_and_insurance_from_cif():
    assert inc.us_dutiable_value_deductions("FOB") == []
    assert inc.us_dutiable_value_deductions("CIF") == [Cost.MAIN_CARRIAGE, Cost.INSURANCE]
    assert Cost.IMPORT_CLEARANCE in inc.us_dutiable_value_deductions("DDP")


def test_goods_go_on_our_books_when_loaded_under_fob():
    assert inc.on_books_at("FOB") is Event.LOADED_ON_BOARD
    assert inc.on_books_at("DAP") is Event.AT_DESTINATION
    # Title is the contract's choice, not the Incoterm's.
    assert inc.on_books_at("FOB", TitleTransfer.ON_RECEIPT) is Event.RECEIVED_AT_WAREHOUSE
    assert inc.on_books_at("FOB", TitleTransfer.ON_FULL_PAYMENT) is Event.BALANCE_PAID


def test_checks_named_place_and_container_terms():
    codes = {a.code for a in inc.check("FOB", "", containerized=True)}
    assert codes == {"no_named_place", "container_on_sea_term"}
    assert inc.check("FCA", "Yantian CFS", containerized=True) == []
    assert inc.check("CIF", "Newark", containerized=False, mode="air")[0].code == "sea_term_wrong_mode"
    assert inc.check("XYZ", "x", containerized=False)[0].code == "unknown_term"
    assert {a.code for a in inc.check("DDP", "Newark", containerized=True)} == {"ddp_importer_of_record"}


def test_lower_case_codes_are_accepted():
    assert inc.get("fob").code == "FOB"
