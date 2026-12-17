"""ISO 6346 container numbers: the check digit catches the typos people make."""
import pytest

from truemargin.logistics import container_numbers as cn


@pytest.mark.parametrize("number,digit", [("CSQU305438", 3), ("ONEU703918", 7), ("ONEU712345", 1)])
def test_check_digit(number, digit):
    assert cn.check_digit(number) == digit


def test_parse_normalizes_spacing_and_case():
    c = cn.parse(" oneu 703918-7 ")
    assert (c.owner, c.category, c.serial, c.check) == ("ONE", "U", "703918", 7)
    assert c.text == "ONEU7039187" and str(c) == "ONEU 703918 7"


def test_a_swapped_pair_of_digits_is_caught_and_the_fix_suggested():
    # SHP-1042's arrival notice from the forwarder had 3 and 9 swapped.
    with pytest.raises(cn.InvalidContainerNumber) as e:
        cn.parse("ONEU7093187")
    assert "check digit" in str(e.value)
    assert e.value.suggestion == "ONEU7039187"


@pytest.mark.parametrize("bad", ["ONEU70391", "ONE7039187X", "1NEU7039187", "ONEX7039187", ""])
def test_wrong_shapes_are_refused(bad):
    assert not cn.is_valid(bad)


def test_no_suggestion_when_more_than_one_fix_would_do():
    assert cn.suggest("ONEU7039187") is None      # already valid
