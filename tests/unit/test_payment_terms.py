"""Day 5: payment terms read from the invoice's words and held against the PO's."""
import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin import payment_terms as pt
from truemargin import purchasing


def po(name="po_1042"):
    return purchasing.from_json(load_json(f"example/{name}.json"))


@pytest.mark.parametrize("text", [
    "30% T/T deposit with order, 70% T/T against copy of B/L",                      # Foshan, as invoiced
    "30% T/T in advance, balance 70% T/T before release of original B/L",            # Dongguan, as invoiced
    "30% deposit upon order confirmation; 70% balance against B/L copy",
    "30% T/T in advance and the balance against scanned copy of bill of lading",
])
def test_the_real_ways_factories_write_30_70_against_bl_all_match_the_po(text):
    terms = pt.parse(text)
    assert [(p.percent_bp, p.due) for p in terms.parts] == [(3000, "on_order"), (7000, "against_bl_copy")]
    assert pt.compare(terms, po().terms) is None


def test_balance_before_loading_is_earlier_than_the_po_allows():
    d = pt.compare(pt.parse("30% T/T deposit with order (received), 70% T/T before loading"), po().terms)
    assert d is not None and d.earlier
    assert "70% before loading" in d.message and "70% against bl copy" in d.message


def test_a_bigger_deposit_is_earlier_money_too():
    d = pt.compare(pt.parse("50% T/T deposit with order, 50% T/T against copy of B/L"), po().terms)
    assert d.earlier


def test_paying_later_than_agreed_is_a_difference_but_not_earlier():
    d = pt.compare(pt.parse("30% T/T with order, 70% T/T 30 days after B/L date"), po().terms)
    assert d is not None and not d.earlier
    assert pt.parse("30% with order, 70% 30 days after B/L").parts[1].net_days == 30


@pytest.mark.parametrize("text, why", [
    ("", "no payment terms"),
    ("L/C at sight", "letters of credit"),
    ("30% deposit, 60% against copy of B/L", "adds up to 90%"),
    ("30% T/T, 70% T/T when convenient", "cannot tell when"),
])
def test_what_it_cannot_read_it_says_so(text, why):
    with pytest.raises(pt.Unreadable, match=why):
        pt.parse(text)


TRIGGERS = {"against copy of B/L": "against_bl_copy", "before loading": "before_loading",
            "before shipment": "before_loading", "on arrival": "on_arrival",
            "before release of original B/L": "against_bl_copy"}


@given(deposit=st.integers(min_value=1, max_value=99), trigger=st.sampled_from(sorted(TRIGGERS)))
def test_any_deposit_and_trigger_reads_back_and_adds_to_100(deposit, trigger):
    terms = pt.parse(f"{deposit}% T/T deposit with order, {100 - deposit}% T/T {trigger}")
    assert terms.total_bp == 10000
    assert terms.parts == (pt.Part(deposit * 100, "on_order"), pt.Part((100 - deposit) * 100, TRIGGERS[trigger]))
    same = deposit == 30 and TRIGGERS[trigger] == "against_bl_copy"
    assert (pt.compare(terms, po().terms) is None) == same


@given(deposit=st.integers(min_value=0, max_value=100))
def test_earlier_means_more_money_out_by_some_point(deposit):
    terms = pt.parse(f"{deposit}% T/T with order, balance against copy of B/L") if deposit < 100 else \
        pt.parse("100% T/T with order")
    d = pt.compare(terms, po().terms)
    if deposit == 30:
        assert d is None
    else:
        assert d.earlier == (deposit > 30)
