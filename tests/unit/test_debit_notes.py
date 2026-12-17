"""Day 13, pure code: who bears a short, the insurer's sums, the note, its PDF and the credit ledger."""
import io
from datetime import date

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin import pdf
from truemargin.matching import credit, debit_note_pdf, insurance, liability
from truemargin.matching import debit_note as dn
from truemargin.matching.debit_note import Decision, Settlement
from truemargin.money import Money

USD = "USD"


def usd(s):
    return Money.of(s, USD)


# ---- whose loss is it ----------------------------------------------------------------------------------

def test_the_lamps_19_cartons_of_5_against_100_invoiced_are_short_packed():
    s = liability.split(invoiced=100, packed=95, received=95, incoterm="FOB")
    assert (s.short_packed, s.lost_in_transit, s.unproven, s.missing) == (5, 0, 0, 5)
    assert (s.supplier_quantity, s.ours_quantity, s.risk_ours_in_transit) == (5, 0, True)
    assert "never packed" in s.explain()[0] and "under any Incoterm" in s.explain()[0]


def test_packed_100_received_95_under_fob_is_ours_in_transit():
    s = liability.split(invoiced=100, packed=100, received=95, incoterm="FOB")
    assert (s.short_packed, s.lost_in_transit, s.supplier_quantity, s.ours_quantity) == (0, 5, 0, 5)
    assert "cargo insurance or the carrier" in s.explain()[0]


def test_under_ddp_a_transit_loss_and_damage_are_the_sellers():
    s = liability.split(invoiced=100, packed=100, received=95, damaged=2, incoterm="DDP")
    assert (s.risk_ours_in_transit, s.supplier_quantity, s.ours_quantity) == (False, 7, 0)


def test_the_oak_tables_3_damaged_under_fob_are_ours_not_the_factorys():
    s = liability.split(invoiced=240, packed=240, received=240, damaged=3, incoterm="FOB")
    assert (s.missing, s.supplier_quantity, s.ours_quantity) == (0, 0, 3)


def test_with_no_packing_list_nothing_is_claimed_from_anyone_yet():
    s = liability.split(invoiced=100, packed=None, received=95)
    assert (s.unproven, s.supplier_quantity, s.ours_quantity) == (5, 0, 0)
    assert "ask the factory for it" in s.explain()[0]


def test_an_unknown_incoterm_counts_as_our_risk():
    assert liability.risk_ours_in_transit("XYZ") is True
    assert liability.risk_ours_in_transit("CIF") is True and liability.risk_ours_in_transit("DAP") is False


def test_counts_cannot_be_negative_or_more_damaged_than_received():
    with pytest.raises(ValueError):
        liability.split(invoiced=-1, packed=0, received=0)
    with pytest.raises(ValueError):
        liability.split(invoiced=10, packed=10, received=2, damaged=3)


@given(st.integers(0, 500), st.integers(0, 500), st.integers(0, 500))
def test_short_packed_and_lost_in_transit_always_add_up_to_what_is_missing(invoiced, packed, received):
    s = liability.split(invoiced, packed, received)
    assert s.short_packed + s.lost_in_transit == s.missing
    assert s.short_packed >= 0 and s.lost_in_transit >= 0


# ---- cargo insurance --------------------------------------------------------------------------------------

def test_insured_value_is_cif_plus_ten_percent_rounded_up():
    assert insurance.insured_value(usd("14000.00")) == usd("15400.00")
    assert insurance.insured_value(Money(1, USD)) == Money(2, USD)          # 1.1 cents rounds up to 2


def test_theft_is_inside_a_but_not_b_or_c_and_short_packing_never():
    assert insurance.covered("A", "theft") and not insurance.covered("B", "theft") and not insurance.covered("c", "theft")
    assert not insurance.covered("A", "short_packed")
    assert not insurance.covered("A", "something_new")


def test_five_lamps_lost_in_transit_fall_under_a_250_excess():
    est = insurance.estimate(5, 100, cif=usd("2400.00"), excess=usd("250.00"))
    assert (est.insured_value, est.insured_loss, est.payable, est.worth_claiming) == (
        usd("2640.00"), usd("132.00"), usd("0.00"), False)
    with pytest.raises(ValueError):
        insurance.estimate(6, 5, cif=usd("1.00"), excess=usd("0"))


def test_carrier_notice_is_three_days_and_suit_is_one_year():
    assert insurance.notice_deadlines(date(2026, 11, 24)) == {"carrier_notice": date(2026, 11, 27),
                                                             "carrier_suit": date(2027, 11, 24)}
    assert insurance.notice_deadlines(date(2028, 2, 29))["carrier_suit"] == date(2029, 2, 28)


# ---- the note -------------------------------------------------------------------------------------------

def test_numbers_are_dn_year_and_four_digits():
    assert dn.number(2026, 1) == "DN-2026-0001" and dn.parse_number("dn-2026-0042") == (2026, 42)
    for bad in ((2026, 0), (2026, 10000), (99, 1)):
        with pytest.raises(dn.Invalid):
            dn.number(*bad)


def test_status_only_moves_forward():
    dn.check_transition("draft", "pending_decision")
    dn.check_transition("pending_decision", "approved")
    dn.check_transition("approved", "applied")
    for old, new in (("approved", "draft"), ("rejected", "approved"), ("applied", "approved"), ("draft", "applied")):
        with pytest.raises(dn.NotAllowed):
            dn.check_transition(old, new)


def test_a_person_decides_and_it_is_never_the_drafter_or_the_system_role():
    clerk = "arn:aws:iam::111122223333:user/ap-clerk"
    assert dn.check_decider(clerk, dn.SYSTEM) == clerk
    assert dn.check_decider("arn:aws:sts::111122223333:assumed-role/controller/kamran", dn.SYSTEM)
    for bad in (dn.SYSTEM, "", "ap-clerk", "arn:aws:iam::111122223333:role/x"):
        with pytest.raises(dn.NotAllowed):
            dn.check_decider(bad, dn.SYSTEM)
    with pytest.raises(dn.NotAllowed):
        dn.check_decider(clerk, clerk)
    with pytest.raises(dn.NotAllowed):
        dn.check_decider("arn:aws:sts::111122223333:assumed-role/dn-role/session", dn.SYSTEM, {"dn-role"})


def test_only_a_rejection_needs_a_reason():
    assert dn.check_reason(Decision.APPROVE_CREDIT, None) == ""
    with pytest.raises(dn.Invalid):
        dn.check_reason(Decision.REJECT, "  short  ")
    assert Decision.REJECT.settlement is None and Decision.APPROVE_REFUND.settlement is Settlement.REFUND


def test_amounts_in_words_the_way_factories_write_them():
    assert dn.amount_in_words(usd("110.00")) == "SAY US DOLLARS ONE HUNDRED AND TEN ONLY"
    assert dn.amount_in_words(usd("13730.05")) == (
        "SAY US DOLLARS THIRTEEN THOUSAND SEVEN HUNDRED AND THIRTY AND CENTS FIVE ONLY")
    assert dn.amount_in_words(Money.of("256.50", "CNY")) == (
        "SAY CHINESE YUAN TWO HUNDRED AND FIFTY-SIX AND FEN FIFTY ONLY")


def test_the_reason_quotes_their_own_documents_back():
    text = dn.compose_reason(item_code="LY-LP-2210", invoiced=100, packed=95, cartons=19, units_per_carton=5,
                             carton_numbers="241-259", packing_list_number="LY-PL-260918",
                             invoice_number="LY-CI-260918", received=95, received_on=date(2026, 11, 24),
                             warehouse="Harborview 3PL - Newark", short=5)
    assert "packs item LY-LP-2210 in cartons 241-259: 19 cartons x 5 pcs = 95 pcs" in text
    assert "counted 95 pcs on 2026-11-24, exactly what the cartons hold." in text
    assert text.endswith("we debit your account with their invoiced value.")


def lamp_note(**kw):
    line = dn.NoteLine(item_code="LY-LP-2210", description="Ceramic table lamp sage glaze, linen shade, US plug",
                       sku="LAMP-CER-SAGE", invoiced=100, packed=95, cartons=19, units_per_carton=5, received=95,
                       short=5, unit_price=usd("22.00"))
    base = dict(number="DN-2026-0001", issue_date=date(2026, 11, 25), supplier_code="FSLY",  # noqa: C408
                supplier=dn.Party("Foshan Lumen Home Co., Ltd.", "Shunde, Foshan, Guangdong, China"),
                buyer=dn.BUYER, po_number="PO-1042", invoice_number="LY-CI-260918", invoice_date=date(2026, 10, 18),
                packing_list_number="LY-PL-260918", carton_numbers="241-259", shipment_ref="SHP-1042",
                received_on=date(2026, 11, 24), warehouse="Harborview 3PL - Newark", incoterm="FOB",
                named_place="Yantian, Shenzhen", line=line, reason="Short packed.")
    return dn.DebitNote(**{**base, **kw})


def test_the_note_total_is_short_times_billed_price():
    assert lamp_note().total == usd("110.00")


# ---- the PDF ---------------------------------------------------------------------------------------------

def text_of(data: bytes) -> str:
    from pypdf import PdfReader
    return " ".join((PdfReader(io.BytesIO(data)).pages[0].extract_text() or "").split())


def test_the_pdf_is_the_same_bytes_every_time_and_reads_back():
    a, b = debit_note_pdf.render(lamp_note()), debit_note_pdf.render(lamp_note())
    assert a == b and a.startswith(b"%PDF-1.4") and a.rstrip().endswith(b"%%EOF")
    text = text_of(a)
    for want in ("DEBIT NOTE", "DRAFT FOR APPROVAL", "19 cartons x 5 pcs", "110.00", "Oakline Home Co."):
        assert want in text, want


def test_the_issued_pdf_names_the_settlement_and_drops_the_draft_banner():
    credit_pdf = text_of(debit_note_pdf.render(lamp_note(), issued=True, settlement=Settlement.CREDIT_NEXT_PO,
                                               applied_to="PO-1044"))
    refund_pdf = text_of(debit_note_pdf.render(lamp_note(), issued=True, settlement=Settlement.REFUND))
    assert "DRAFT FOR APPROVAL" not in credit_pdf and "PO-1044" in credit_pdf
    assert "refund" in refund_pdf.lower() and "PO-1044" not in refund_pdf


def test_text_wraps_inside_its_width_and_non_ascii_is_replaced():
    lines = pdf.wrap("word " * 60, 200, 9)
    assert len(lines) > 1 and all(pdf.width(ln, 9) <= 200 for ln in lines)
    doc = pdf.Document("t", "a")
    doc.page().text(50, 50, "Foshan – 佛山")
    assert b"(Foshan ? ??)" in doc.to_bytes()


# ---- the credit ledger -------------------------------------------------------------------------------------

def test_credit_applies_once_and_never_beyond_what_was_raised():
    led = credit.Ledger()
    led.raise_credit("DN-2026-0001", "FSLY", usd("110.00"))
    led.apply("DN-2026-0001", "PO-1044", usd("110.00"))
    assert led.balance("FSLY", USD) == usd("0.00")
    with pytest.raises(credit.Duplicate):
        led.apply("DN-2026-0001", "PO-1044", usd("0.01"))
    with pytest.raises(credit.Overdrawn):
        led.apply("DN-2026-0001", "PO-1045", usd("0.01"))
    with pytest.raises(credit.Duplicate):
        led.raise_credit("DN-2026-0001", "FSLY", usd("110.00"))
    with pytest.raises(credit.CreditError):
        led.refund("DN-2026-0001", Money(1, "CNY"), "TT")


def test_nothing_is_applied_from_a_note_that_raised_nothing():
    with pytest.raises(credit.CreditError):
        credit.Ledger().apply("DN-2026-0009", "PO-1044", usd("1.00"))


@given(st.integers(1, 100_000),
       st.lists(st.tuples(st.sampled_from(["apply", "refund"]), st.integers(1, 60_000)), max_size=12))
def test_the_balance_never_goes_negative_and_uses_sum_to_the_credit(raised, uses):
    led = credit.Ledger()
    led.raise_credit("DN-2026-0001", "FSLY", Money(raised, USD))
    for i, (kind, amt) in enumerate(uses):
        try:
            if kind == "apply":
                led.apply("DN-2026-0001", f"PO-{2000 + i}", Money(amt, USD))
            else:
                led.refund("DN-2026-0001", Money(amt, USD), f"TT{i}")
        except credit.Overdrawn:
            pass
        bal = led.balance("FSLY", USD)
        used = sum(e.amount.minor for e in led.entries if e.kind != "raised")
        assert bal.minor >= 0 and used + bal.minor == raised
