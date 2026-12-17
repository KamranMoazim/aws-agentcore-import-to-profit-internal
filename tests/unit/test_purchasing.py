from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin import purchasing
from truemargin.incoterms import Event
from truemargin.money import Money
from truemargin.purchasing import DueEvent, PaymentTermSpec, Problems


def po(name="po_1042"):
    return purchasing.from_json(load_json(f"example/{name}.json"))


def test_po_1042_totals_and_instalments():
    p = po()
    assert p.total == Money.of("13840.00", "USD")
    dep, bal = p.instalments()
    assert (dep.amount, dep.due) == (Money.of("4152.00", "USD"), DueEvent.ON_ORDER)
    assert (bal.amount, bal.due) == (Money.of("9688.00", "USD"), DueEvent.AGAINST_BL_COPY)


def test_po_1043_is_in_yuan():
    p = po("po_1043")
    assert p.total == Money.of("44300.00", "CNY")
    assert [i.amount.minor for i in p.instalments()] == [1329000, 3101000]


def test_fob_container_po_is_valid_with_a_warning():
    warnings = purchasing.validate(po())
    assert len(warnings) == 1 and warnings[0].startswith("container_on_sea_term")
    assert po().on_books_at() is Event.LOADED_ON_BOARD


def test_rejects_what_a_factory_po_must_not_have():
    p = po()
    bad = replace(p, po_number="1042", named_place="", terms=(PaymentTermSpec("deposit", 3000, DueEvent.ON_ORDER),),
                  lines=p.lines + (replace(p.lines[0], quantity=0),))
    with pytest.raises(Problems) as e:
        purchasing.validate(bad)
    text = " | ".join(e.value.errors)
    for expected in ("PO-1042", "no_named_place", "quantity must be positive", "100%", "appears twice"):
        assert expected in text


def test_rejects_a_line_priced_in_another_currency():
    p = po()
    bad = replace(p, lines=(replace(p.lines[0], unit_price=Money.of("48.50", "CNY")),))
    with pytest.raises(Problems, match="priced in CNY"):
        purchasing.validate(bad)


def test_bad_json_is_a_problem_not_a_crash():
    with pytest.raises(Problems):
        purchasing.from_json({"po_number": "PO-1"})
    raw = load_json("example/po_1042.json")
    raw["lines"][0]["unit_price"] = "48.505"
    with pytest.raises(Problems):
        purchasing.from_json(raw)


def test_json_round_trip():
    p = po()
    assert purchasing.from_json(purchasing.to_json(p)) == p
    out = purchasing.to_json(p)
    assert out["total"] == "13840.00"
    assert out["buyer_pays"][0] == "main_carriage"


@given(st.integers(min_value=1, max_value=10**10), st.integers(min_value=1, max_value=9999))
def test_instalments_always_add_up_to_the_total(total_minor, deposit_bp):
    p = po()
    p = replace(p, lines=(replace(p.lines[0], quantity=1, unit_price=Money(total_minor, "USD")),),
                terms=(PaymentTermSpec("deposit", deposit_bp, DueEvent.ON_ORDER),
                       PaymentTermSpec("balance", 10000 - deposit_bp, DueEvent.AGAINST_BL_COPY)))
    assert sum(i.amount.minor for i in p.instalments()) == total_minor
