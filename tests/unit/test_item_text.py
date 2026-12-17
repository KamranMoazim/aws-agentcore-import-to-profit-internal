"""Reading the variant out of a description: size, colour, plug."""
import pytest

from truemargin import item_text as t


def test_sizes_are_read_in_mm_and_in_any_order():
    a = t.attributes("Stonewashed linen throw 130x170 oatmeal")
    b = t.attributes("Linen throw 170 x 130 cm, oat")
    assert a.dims_mm == b.dims_mm == frozenset({(1300, 1700)})


def test_a_single_size_and_other_units():
    assert t.attributes("Round wall mirror 80cm, solid oak frame").dims_mm == frozenset({(800,)})
    assert t.attributes("Tray 300x200mm").dims_mm == frozenset({(200, 300)})
    assert t.attributes('Cushion 18x18"').dims_mm == frozenset({(457, 457)})


def test_colour_words_mean_the_same_colour():
    assert t.attributes("linen throw oatmeal").colours == t.attributes("Linen throw, oat").colours == {"oat"}
    assert t.attributes("grey").colours == t.attributes("gray").colours


def test_materials_are_not_colours():
    assert t.attributes("Solid oak side table, linen shade, ceramic").colours == frozenset()


def test_plugs():
    assert t.attributes("lamp, US plug").plugs == {"US"}
    assert t.attributes("lamp, UK-plug").plugs == {"UK"}
    assert t.attributes("lamp, plug-in").plugs == frozenset()


@pytest.mark.parametrize("line,candidate,word", [
    ("Stonewashed linen throw 150x200 oatmeal", "Linen throw 130x170, oat", "size"),
    ("Solid oak side table 45x45x58cm walnut stain", "Solid oak side table 45x45x58cm natural lacquer", "colour"),
    ("Ceramic table lamp sage glaze, linen shade, UK plug", "Sage glaze, linen shade, US plug", "plug"),
])
def test_different_variants_conflict(line, candidate, word):
    found = t.conflicts(t.attributes(line), t.attributes(candidate))
    assert len(found) == 1 and found[0].startswith(word)


def test_silence_is_not_a_conflict():
    # The SKU name says nothing about size; that is not evidence of a different size.
    assert t.conflicts(t.attributes("Solid oak side table 45x45x58cm natural lacquer"),
                       t.attributes("Oak side table, natural")) == []


def test_conflict_message_reads_like_a_person_wrote_it():
    assert t.conflicts(t.attributes("throw 150x200"), t.attributes("throw 130x170")) == ["size 150x200cm vs 130x170cm"]


def test_normalize_writes_sizes_one_way():
    assert t.normalize("Solid OAK side table 45 x 45 x 58 cm, natural (lacquer)") == \
        "solid oak side table 45x45x58 cm natural lacquer"
    assert t.normalize("45×45×58cm") == "45x45x58cm"
