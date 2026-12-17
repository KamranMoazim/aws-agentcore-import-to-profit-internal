"""Weights in grams, volumes in cm3, carton sizes in mm: read from text, never through a float."""
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin import measures


@pytest.mark.parametrize("text,grams", [
    ("3,480.00 KGS", 3_480_000), ("14.5", 14_500), ("370.5 kg", 370_500), ("0.4 KGM", 400),
    ("1,200 KGS", 1_200_000), ("10 LBS", 4_536), ("1 lb", 454),
])
def test_weights(text, grams):
    assert measures.parse_weight(text) == grams


def test_weight_unit_comes_from_the_column_header_when_the_cell_has_none():
    assert measures.parse_weight("22.05", default_unit="LBS") == 10_002


@pytest.mark.parametrize("text", ["1,5", "12,50 KGS", "abc", "-3", "4 tonnes"])
def test_weights_we_refuse(text):
    with pytest.raises(ValueError):
        measures.parse_weight(text)


def test_blank_is_none_not_zero():
    assert measures.parse_weight("  ") is None and measures.parse_volume(None) is None


@pytest.mark.parametrize("text,cm3", [
    ("49.440", 49_440_000), ("0.206 CBM", 206_000), ("0.36 M3", 360_000), ("3.857", 3_857_000),
    ("1 CU FT", 28_317), ("35.3147 cft", 1_000_001),
])
def test_volumes(text, cm3):
    assert measures.parse_volume(text) == cm3


@pytest.mark.parametrize("text,mm", [
    ("55x55x68", (550, 550, 680)), ("55*55*68 CM", (550, 550, 680)), ("550X550X680MM", (550, 550, 680)),
    ("60 x 40 x 45 cm", (600, 400, 450)), ("24x18x20 IN", (610, 457, 508)), ("55.5x40x30", (555, 400, 300)),
])
def test_carton_sizes(text, mm):
    assert measures.parse_dimensions(text) == mm


@pytest.mark.parametrize("text", ["55x55", "55-55-68", "0x40x40", "55x55x68x2"])
def test_carton_sizes_we_refuse(text):
    with pytest.raises(ValueError):
        measures.parse_dimensions(text)


def test_carton_volume_in_cm3():
    assert measures.carton_volume_cm3((550, 550, 680)) == 205_700         # 0.2057 CBM
    assert measures.carton_volume_cm3((555, 401, 301)) == 66_989          # 66,989.055 rounds down


def test_how_messages_print_them():
    assert measures.kg(3_480_500) == "3,480.5 kg" and measures.kg(9_600) == "9.6 kg"
    assert measures.cbm(56_935_500) == "56.936 CBM" and measures.cbm(120_000) == "0.120 CBM"


def test_transposed_digits_hint():
    assert measures.looks_transposed(693_400, 639_400, 100)      # 693.4 vs 639.4
    assert not measures.looks_transposed(693_400, 639_500, 100)
    assert not measures.looks_transposed(639_400, 639_400, 100)


@given(st.decimals(min_value=0, max_value=Decimal("99999.999"), places=3))
def test_any_kg_figure_becomes_exact_grams(value):
    assert measures.parse_weight(f"{value:,.3f} KGS") == int(value * 1000)


@given(st.decimals(min_value=0, max_value=Decimal("999.999"), places=3))
def test_any_cbm_figure_becomes_exact_cm3(value):
    assert measures.parse_volume(f"{value:.3f}") == int(value * 1_000_000)


@given(st.integers(min_value=10, max_value=99_999), st.integers(min_value=0, max_value=3))
def test_swapping_two_adjacent_digits_always_looks_transposed(n, i):
    digits = list(str(n))
    if i >= len(digits) - 1 or digits[i] == digits[i + 1]:
        return
    digits[i], digits[i + 1] = digits[i + 1], digits[i]
    assert measures.looks_transposed(n * 100, int("".join(digits)) * 100, 100)


@given(st.integers(1, 2000), st.integers(1, 2000), st.integers(1, 2000))
def test_carton_volume_matches_cm_arithmetic_for_whole_centimetres(l, w, h):
    assert measures.carton_volume_cm3((l * 10, w * 10, h * 10)) == l * w * h
