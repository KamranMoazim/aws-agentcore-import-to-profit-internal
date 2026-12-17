"""Units of measure: what the supplier counts in, converted to what we count in."""
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin import uom
from truemargin.money import Money


@pytest.mark.parametrize("printed,canon", [
    ("PCS", "EA"), ("pcs", "EA"), ("PC", "EA"), ("Pieces", "EA"), ("EA", "EA"), ("SET", "SET"), ("sets", "SET"),
    ("PRS", "PR"), ("Pair", "PR"), ("CTNS", "CTN"), ("Carton", "CTN"), ("DOZ", "DZ"), ("pack", "PK"), ("BOX", "BOX"),
    ("P.C.S.", "EA")])
def test_printed_units_have_one_name_each(printed, canon):
    assert uom.parse_unit(printed) == canon


@pytest.mark.parametrize("printed", ["", None, "KGS", "M", "ROLL", "yards"])
def test_units_we_do_not_know_are_refused_not_guessed(printed):
    with pytest.raises(uom.UnitError):
        uom.parse_unit(printed)


@pytest.mark.parametrize("text,hint", [
    ("Ceramic table lamp sage glaze, linen shade, US plug, set of 2", ("SET", 2)),
    ("Linen napkin 45x45 oat 4pcs/set", ("SET", 4)),
    ("Glass tumbler 3-piece set", ("SET", 3)),
    ("Beeswax candle pack of 6", ("PK", 6)),
    ("Tea towel 3-pack", ("PK", 3)),
    ("Ceramic coaster 12 pcs/ctn", ("CTN", 12)),
    ("Linen curtain panel, a pair of panels 140x250", ("PR", 2)),
])
def test_pack_sizes_are_read_from_descriptions(text, hint):
    h = uom.pack_hint(text)
    assert (h.uom, h.count) == hint and h.evidence.lower() in text.lower()


@pytest.mark.parametrize("text", ["Solid oak side table 45x45x58cm natural lacquer", "set of 1 lamp", "Round mirror 80cm"])
def test_no_pack_hint_where_there_is_none(text):
    assert uom.pack_hint(text) is None


def test_a_set_of_two_converts_to_two_eaches():
    conv = uom.Conversion("SET", 2)
    assert uom.base_quantity(50, "SETS", conv) == 100
    assert uom.unit_cost(Money(4200, "USD"), conv) == 2100     # 42.00 a set is 21.00 a lamp


def test_pieces_of_an_item_bought_in_pieces():
    assert uom.base_quantity(240, "PCS", uom.Conversion("EA", 1)) == 240


def test_dozens_convert_for_an_item_confirmed_in_eaches():
    assert uom.base_quantity(2, "DZ", uom.Conversion("EA", 1)) == 24


def test_cartons_of_an_item_confirmed_in_pieces_say_nothing_about_pieces():
    with pytest.raises(uom.UnitError, match="CTN but the item was confirmed in EA"):
        uom.base_quantity(10, "CTN", uom.Conversion("EA", 1))


def test_pieces_of_an_item_bought_in_sets_are_refused():
    # A factory that prints PCS for a set of 2: is that 50 lamps or 100? A person asks the factory.
    with pytest.raises(uom.UnitError, match="EA but the item was confirmed in SET"):
        uom.base_quantity(50, "PCS", uom.Conversion("SET", 2))


@pytest.mark.parametrize("bad", [("EA", 2), ("DZ", 10), ("SET", 0), ("CTN", -6), ("KG", 1)])
def test_conversions_that_cannot_be_true_are_refused(bad):
    with pytest.raises(uom.UnitError):
        uom.Conversion(*bad)


def test_conversions_are_whole_numbers():
    with pytest.raises(uom.UnitError):
        uom.Conversion("SET", True)


def test_quantity_must_be_whole():
    with pytest.raises(uom.UnitError):
        uom.base_quantity(-1, "PCS", uom.Conversion("EA", 1))


def test_the_running_example_lamps_in_cartons_of_five():
    assert uom.to_packs(95, 5) == (19, 0)
    assert uom.to_packs(100, 5) == (20, 0)
    assert uom.to_packs(97, 5) == (19, 2)


@given(qty=st.integers(0, 100_000), per=st.integers(1, 500), price=st.integers(0, 10_000_000))
def test_conversion_never_changes_what_the_line_costs(qty, per, price):
    conv = uom.Conversion("CTN", per)
    base = uom.base_quantity(qty, "CTN", conv)
    assert base == qty * per
    # cost per base unit times base units is the line total, to the minor unit, with no rounding
    assert uom.unit_cost(Money(price, "USD"), conv) * base == price * qty
    if base:
        assert uom.line_cost_per_base_unit(Money(price * qty, "USD"), base) == Fraction(price, per)


@given(base=st.integers(0, 1_000_000), per=st.integers(1, 1000))
def test_packs_and_loose_units_add_back_up(base, per):
    packs, loose = uom.to_packs(base, per)
    assert packs * per + loose == base and 0 <= loose < per
