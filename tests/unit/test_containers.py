"""Container figures as data: they must be internally consistent, and the helpers must use them right."""
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from truemargin import containers


@pytest.mark.parametrize("code", sorted(containers.TYPES))
def test_figures_hang_together(code):
    t = containers.TYPES[code]
    l, w, h = t.inside_mm
    from_size = l * w * h // 1000
    assert abs(from_size - t.internal_cm3) / t.internal_cm3 < 0.002     # internal volume is L x W x H
    assert t.loadable_cm3 < t.internal_cm3                               # nobody fills a box to the roof
    assert t.road_limit_g <= t.max_payload_g                             # the road bites before the box
    assert t.tare_g < t.max_payload_g


def test_teu():
    assert [containers.TYPES[c].teu for c in ("20GP", "40GP", "40HC")] == [1, 2, 2]


@pytest.mark.parametrize("text,code", [("40HC", "40HC"), ("40'HQ", "40HC"), ("40 ft HC", "40HC"),
                                       ("20DV", "20GP"), ("40dc", "40GP")])
def test_names_people_use(text, code):
    assert containers.get(text).code == code


def test_unknown_box():
    with pytest.raises(ValueError, match="unknown container type"):
        containers.get("45HC")


def test_running_example_in_one_40hc():
    f = containers.fill("40HC", 57_017_000, 4_489_900)
    assert f.volume_pct == Decimal("83.8")
    assert f.weight_pct == Decimal("22.5")
    assert f.vgm_estimate_g == 8_389_900


def test_two_boxes_double_the_room():
    assert containers.fill("20GP", 56_000_000, 1_000_000, count=2).volume_pct == Decimal("100.0")
    with pytest.raises(ValueError):
        containers.fill("20GP", 1, 1, count=0)


def test_smallest_that_fits():
    assert containers.smallest_that_fits(20_000_000, 5_000_000) == "20GP"
    assert containers.smallest_that_fits(57_017_000, 4_489_900) == "40GP"
    assert containers.smallest_that_fits(60_000_000, 4_000_000) == "40HC"
    assert containers.smallest_that_fits(20_000_000, 18_000_000) == "40GP"   # heavy: the 20' road limit
    assert containers.smallest_that_fits(70_000_000, 1_000_000) is None


def test_revenue_tons_for_lcl():
    assert containers.revenue_tons(3_720_000, 639_400) == Decimal("3.720")   # throws: pay by volume
    assert containers.revenue_tons(1_200_000, 2_500_000) == Decimal("2.500")  # tiles: pay by weight
    assert containers.revenue_tons(300_000, 100_000) == Decimal(1)            # the minimum
    assert containers.revenue_tons(1_000_001, 0) == Decimal("1.001")          # always rounds up


@given(st.integers(0, 80_000_000), st.integers(0, 30_000_000))
def test_revenue_tons_is_never_less_than_either_measure(cm3, g):
    rt = containers.revenue_tons(cm3, g)
    assert rt >= Decimal(cm3) / 1_000_000 and rt >= Decimal(g) / 1_000_000 and rt >= 1
    assert rt == rt.quantize(Decimal("0.001"))


@given(st.integers(0, 80_000_000), st.integers(0, 30_000_000), st.integers(1, 5_000_000))
def test_more_cargo_never_costs_less(cm3, g, extra):
    assert containers.revenue_tons(cm3 + extra, g) >= containers.revenue_tons(cm3, g)
    assert containers.revenue_tons(cm3, g + extra) >= containers.revenue_tons(cm3, g)
