"""Exact, suggested, unknown: the matcher's verdict from a line, a mapping and the search's candidates."""
from decimal import Decimal
from fractions import Fraction

import pytest

from tests.conftest import load_json
from truemargin import item_text, sku_match, uom
from truemargin.sku_match import Candidate, Line, Mapping

LAMP = "Ceramic table lamp sage glaze, linen shade, US plug"
LAMP_SKU = item_text.attributes("Ceramic table lamp, sage. Sage glaze, linen shade, US plug, UL listed.")


def cand(sku, sim, text, via="sku"):
    return Candidate(sku, sku, Decimal(sim), via, text, item_text.attributes(text))


def line(code="LY-LP-2210", descr=LAMP, unit="PCS", qty=100, price=2200):
    return Line("FSLY", code, descr, unit, qty, price, "USD")


def test_a_confirmed_mapping_is_exact_and_converts():
    m = Mapping("LAMP-CER-SAGE", uom.Conversion("EA", 1), LAMP_SKU)
    r = sku_match.match(line(), m, [])
    assert (r.status, r.sku, r.base_quantity, r.cost_per_base_minor) == ("exact", "LAMP-CER-SAGE", 100, 2200)
    assert r.usable and r.checks == ()


def test_a_set_of_two_costs_half_per_lamp_once_confirmed():
    m = Mapping("LAMP-CER-SAGE", uom.Conversion("SET", 2), LAMP_SKU)
    r = sku_match.match(line("LY-LP-2210-S2", LAMP + ", set of 2", "SETS", 50, 4200), m, [])
    assert r.base_quantity == 100 and r.cost_per_base_minor == Fraction(2100)
    assert r.usable


def test_exact_but_in_the_wrong_unit_is_held():
    m = Mapping("LAMP-CER-SAGE", uom.Conversion("EA", 1), LAMP_SKU)
    r = sku_match.match(line(unit="CTN", qty=20), m, [])
    assert r.status == "exact" and r.base_quantity is None and not r.usable
    assert [c.code for c in r.checks] == ["unit_differs"]


def test_a_reused_code_with_a_different_product_is_held():
    # Same code LY-LP-2210, but this time the factory wrote UK plug.
    m = Mapping("LAMP-CER-SAGE", uom.Conversion("EA", 1), LAMP_SKU)
    r = sku_match.match(line(descr=LAMP.replace("US", "UK")), m, [])
    assert r.status == "exact" and not r.usable
    assert r.checks[0].code == "description_changed" and "plug UK vs US" in r.checks[0].message


def test_without_a_mapping_even_a_perfect_neighbour_is_only_a_suggestion():
    r = sku_match.match(line(), None, [cand("LAMP-CER-SAGE", "1.000", LAMP)])
    assert r.status == "suggested" and r.sku is None and r.base_quantity is None and not r.usable
    assert r.suggestions[0].sku == "LAMP-CER-SAGE"


def test_variants_that_agree_rank_above_closer_ones_that_do_not():
    # The embedding put the wrong size first. The ranking puts the right one first and says why.
    r = sku_match.match(line("BW-TH-15020", "Stonewashed linen throw 150x200 oatmeal"), None, [
        cand("THROW-LIN-130", "0.91", "Linen throw 130x170, oat"),
        cand("THROW-LIN-150", "0.89", "Linen throw 150x200, oat")])
    assert [s.sku for s in r.suggestions] == ["THROW-LIN-150", "THROW-LIN-130"]
    assert r.suggestions[0].conflicts == () and r.suggestions[1].conflicts == ("size 150x200cm vs 130x170cm",)


def test_best_neighbour_per_sku_and_profiles_merge_across_neighbours():
    # The SKU's own text has no plug; a confirmed item of that SKU says US plug.
    r = sku_match.match(line("LY-LP-2210-UK", LAMP.replace("US", "UK")), None, [
        cand("LAMP-CER-SAGE", "0.766", "Ceramic table lamp, sage"),
        cand("LAMP-CER-SAGE", "0.890", "LY-LP-2210: " + LAMP, via="supplier_item")])
    assert len(r.suggestions) == 1
    s = r.suggestions[0]
    assert (s.similarity, s.via, s.conflicts) == (Decimal("0.890"), "supplier_item", ("plug UK vs US",))
    assert [c.code for c in r.checks] == ["only_other_variants"]


def test_below_the_floor_is_unknown():
    r = sku_match.match(line("LY-MR-0800", "Round wall mirror 80cm, solid oak frame"), None,
                        [cand("OAK-SIDE-NAT", "0.316", "Oak side table, natural")])
    assert r.status == "unknown" and r.suggestions == ()
    assert [c.code for c in r.checks] == ["no_similar_sku"]


def test_floor_is_inclusive_and_top_k_is_kept():
    cands = [cand(f"SKU-{i}", f"0.{90 - i}", "thing") for i in range(6)] + [cand("LOW", "0.499", "thing")]
    got = sku_match.rank(item_text.attributes("thing"), cands)
    assert [s.sku for s in got] == ["SKU-0", "SKU-1", "SKU-2"]
    assert [s.sku for s in sku_match.rank(item_text.Attributes(), [cand("EDGE", "0.50", "x")])] == ["EDGE"]


def test_ties_are_broken_by_sku_so_the_queue_is_stable():
    got = sku_match.rank(item_text.Attributes(), [cand("B", "0.8", "x"), cand("A", "0.8", "x")])
    assert [s.sku for s in got] == ["A", "B"]


def test_a_set_printed_as_pieces_is_flagged():
    r = sku_match.match(line("LY-LP-2210-S2", LAMP + ", set of 2", "PCS", 50, 4200), None,
                        [cand("LAMP-CER-SAGE", "0.88", LAMP)])
    assert r.pack == uom.PackHint("SET", 2, "set of 2")
    assert [c.code for c in r.checks] == ["pack_in_description"]


def test_an_unknown_unit_is_an_error_on_a_suggestion():
    r = sku_match.match(line(unit="ROLL"), None, [cand("LAMP-CER-SAGE", "0.9", LAMP)])
    assert r.checks[0].code == "unknown_unit" and r.checks[0].severity == "error"


def test_the_quote_reads_into_lines():
    supplier, ref, lines = sku_match.lines_from_quote(load_json("example/quote_fsly_q261120.json"))
    assert (supplier, ref) == ("FSLY", "quote:FSLY:LY-Q-261120")
    assert [n for n, _ in lines] == [1, 2, 3, 4, 5]
    assert lines[3][1] == Line("FSLY", "LY-LP-2210-S2", LAMP + ", set of 2", "SETS", 50, 4200, "USD")


@pytest.mark.parametrize("change,message", [
    ({"lines": []}, "at least one line"),
    ({"currency": None}, "currency"),
    ({"currency": "XYZ"}, "currency"),
    ({"lines": [{"item_code": "X", "quantity": 1.5, "unit_price": "1.00"}]}, "whole number"),
    ({"lines": [{"item_code": "X", "quantity": 1, "unit_price": "1.005"}]}, "decimals"),
    ({"lines": [{"line_no": 1, "item_code": "X"}, {"line_no": 1, "item_code": "Y"}]}, "of its own"),
    ({"lines": [{"description": "no code"}]}, "item_code"),
])
def test_bad_quotes_are_refused(change, message):
    d = {**load_json("example/quote_fsly_q261120.json"), **change}
    with pytest.raises(sku_match.Invalid, match=message):
        sku_match.lines_from_quote(d)
