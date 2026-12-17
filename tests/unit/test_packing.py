"""Packing lists on their own: the blueprint, the parser, and every check a single list can fail."""
import copy

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.conftest import load_json
from truemargin import bda, measures, packing
from truemargin.packing import CartonRange, PackingLine, PackingList, Totals


def parsed(name="pl_fsly_260918", **changes):
    result = load_json(f"bda/{name}.result.json")
    for path, value in changes.items():
        node = result["inference_result"]
        *head, leaf = path.split(".")
        for part in head:
            node = node[int(part)] if part.isdigit() else node[part]
        node[leaf] = value
    return packing.from_extraction(bda.normalize(result))


def codes(p):
    return sorted(c.code for c in p.checks)


# ---- blueprint -------------------------------------------------------------------------------

def test_blueprint_is_a_valid_bda_custom_schema():
    bp = bda.load_blueprint("packing_list")
    assert bp["class"] == "Packing list" and bp["type"] == "object"
    line = bp["definitions"]["PackingLine"]["properties"]
    leaves = {**{k: v for k, v in bp["properties"].items() if k != "line_items"}, **line}
    assert len(leaves) >= 25
    for name, spec in leaves.items():
        assert spec["type"] == "string", name                   # weights and CBM come back as text
        assert spec["inferenceType"] == "explicit", name
        assert spec["instruction"].strip(), name
    assert bp["properties"]["line_items"]["items"] == {"$ref": "#/definitions/PackingLine"}


def test_blueprint_asks_for_printed_figures_not_calculated_ones():
    line = bda.load_blueprint("packing_list")["definitions"]["PackingLine"]["properties"]
    assert "Do not calculate" in line["quantity"]["instruction"]
    assert "Do not calculate" in line["volume"]["instruction"]
    assert "Not the per-carton figure" in line["gross_weight"]["instruction"]


def test_packing_list_figures_are_critical_for_review():
    ex = bda.normalize(load_json("bda/pl_fsly_260918.result.json"))
    crit = {f.path for f in ex.fields if f.critical}
    assert {"line_items[0].cartons", "line_items[1].units_per_carton", "line_items[1].gross_weight",
            "total_gross_weight", "total_volume", "packing_list_number"} <= crit
    assert "shipping_marks" not in crit and "line_items[0].description" not in crit


# ---- the running example -------------------------------------------------------------------------

def test_foshan_list_reads_and_its_lamp_cartons_do_not_multiply_out():
    p = parsed()
    pl = p.packing_list
    assert (pl.number, pl.invoice_number, pl.po_number) == ("LY-PL-260918", "LY-CI-260918", "PO-1042")
    assert pl.cartons == 259 and pl.gross_g == 3_850_500 and pl.volume_cm3 == 53_297_000
    lamp = pl.lines[1]
    assert (lamp.cartons, lamp.units_per_carton, lamp.stated_quantity, lamp.packed_quantity) == (19, 5, 100, 95)
    assert lamp.carton_range == CartonRange(241, 259) and lamp.carton_mm == (750, 450, 600)
    assert codes(p) == ["carton_math"]
    (c,) = p.checks
    assert c.severity == "error" and c.path == "line_items[1].quantity"
    assert "19 cartons x 5 = 95, but the quantity column says 100" in c.message


def test_dongguan_list_has_an_honest_part_carton_and_a_transposed_total():
    p = parsed("pl_dgbw_bw261107")
    pl = p.packing_list
    assert [ln.packed_quantity for ln in pl.lines] == [400, 192, 8]
    assert pl.gross_g == 639_400 and pl.stated.gross_g == 693_400
    assert codes(p) == ["total_gross_weight"]
    assert p.checks[0].severity == "error"
    assert "lines add up to 639.4 kg, the total says 693.4 kg" in p.checks[0].message
    assert "two digits swapped" in p.checks[0].message


def test_factory_rounding_of_carton_cbm_is_not_a_mistake():
    # 55x55x68 cm is 0.2057 CBM; the factory prints 0.206 x 240 = 49.440 instead of 49.368.
    table = parsed().packing_list.lines[0]
    assert table.volume_from_size_cm3 == 49_368_000 and table.volume_cm3 == 49_440_000
    assert "volume_vs_carton_size" not in codes(parsed())


# ---- each check, one at a time ---------------------------------------------------------------------

def test_carton_numbers_that_do_not_match_the_carton_count():
    p = parsed(**{"line_items.1.carton_numbers": "241-260"})
    assert "carton_numbers" in codes(p)


def test_overlapping_and_missing_carton_numbers():
    assert "carton_numbers_overlap" in codes(parsed(**{"line_items.1.carton_numbers": "240-258"}))
    gap = parsed(**{"line_items.1.carton_numbers": "242-260"})
    assert "carton_numbers_gap" in codes(gap)
    assert any("no line lists cartons 241-241" in c.message for c in gap.checks)
    assert "carton_numbers_gap" in codes(parsed(**{"line_items.0.carton_numbers": "2-241",
                                                   "line_items.1.carton_numbers": "242-260"}))


def test_net_above_gross_is_impossible():
    p = parsed(**{"line_items.0.net_weight": "3,840.0", "total_net_weight": "4,144.0"})
    assert codes(p) == ["carton_math", "net_over_gross"]


def test_volume_that_the_carton_size_cannot_explain():
    p = parsed(**{"line_items.0.carton_size": "55x55x58", "total_volume": "53.297"})
    (c,) = [c for c in p.checks if c.code == "volume_vs_carton_size"]
    assert c.severity == "warning" and "55x55x58 cm are 42.108 CBM, the line says 49.440 CBM" in c.message


def test_totals_that_do_not_add_up():
    p = parsed(**{"total_cartons": "260", "total_quantity": "345", "total_net_weight": "3,185.0",
                  "total_volume": "53.400"})
    assert codes(p) == ["carton_math", "total_cartons", "total_net_weight", "total_quantity", "total_volume"]
    sev = {c.code: c.severity for c in p.checks}
    assert sev["total_cartons"] == "error" and sev["total_net_weight"] == "warning"


def test_a_tenth_of_a_kilo_is_rounding_not_a_difference():
    assert "total_gross_weight" not in codes(parsed(**{"total_gross_weight": "3,850.6"}))
    assert "total_gross_weight" in codes(parsed(**{"total_gross_weight": "3,850.7"}))


def test_marks_that_do_not_name_the_po():
    p = parsed(**{"shipping_marks": "OAKLINE / NEWARK"})
    assert any(c.code == "marks_without_po" and c.severity == "warning" for c in p.checks)


def test_weights_in_pounds():
    p = parsed(**{"weight_unit": "LBS"})
    assert p.packing_list.lines[0].gross_g == measures.parse_weight("3480 LBS") == 1_578_501


def test_unreadable_and_missing_values_are_errors():
    p = parsed(**{"line_items.0.gross_weight": "3.480,0", "total_cartons": ""})
    assert {"unreadable_value", "missing_field"} <= set(codes(p))
    assert [ln.item_code for ln in p.packing_list.lines] == ["LY-LP-2210"]     # the bad line is left out


def test_zero_cartons_is_refused():
    assert "unreadable_value" in codes(parsed(**{"line_items.0.cartons": "0"}))


def test_no_number_no_packing_list():
    p = parsed(**{"packing_list_number": ""})
    assert p.packing_list is None and "missing_field" in codes(p)


def test_low_confidence_on_a_carton_count_needs_a_person():
    result = load_json("bda/pl_fsly_260918.result.json")
    result["explainability_info"][0]["line_items"][1]["cartons"]["confidence"] = 0.55
    p = packing.from_extraction(bda.normalize(result))
    assert any(c.code == "low_confidence" and c.severity == "error" and c.path == "line_items[1].cartons"
               for c in p.checks)


@pytest.mark.parametrize("text,expected", [("1-240", (1, 240)), ("C/NO. 241-259", (241, 259)), ("33", (33, 33)),
                                           ("260 - 279", (260, 279))])
def test_carton_ranges(text, expected):
    r = packing.parse_carton_range(text)
    assert (r.first, r.last) == expected and r.count == expected[1] - expected[0] + 1


@pytest.mark.parametrize("text", ["9-3", "1-2-3"])
def test_carton_ranges_we_refuse(text):
    with pytest.raises(ValueError):
        packing.parse_carton_range(text)


# ---- no false alarms on a list that is right -------------------------------------------------------

line_spec = st.tuples(st.integers(1, 300), st.integers(1, 48), st.integers(100, 40_000),
                      st.integers(10, 3_000), st.tuples(*[st.integers(20, 120)] * 3))


@given(st.lists(line_spec, min_size=1, max_size=6))
def test_a_consistent_packing_list_raises_nothing(specs):
    lines, first = [], 1
    for i, (ctns, per, net_per_ctn, tare, size_cm) in enumerate(specs):
        dims = tuple(d * 10 for d in size_cm)
        per_ctn_cbm = round(measures.carton_volume_cm3(dims) / 1000) * 1000     # factory rounds each carton
        lines.append(PackingLine(
            line_no=i + 1, item_code=f"IT-{i}", description="", cartons=ctns, units_per_carton=per,
            stated_quantity=ctns * per, unit="PCS", net_g=ctns * net_per_ctn, gross_g=ctns * (net_per_ctn + tare),
            carton_mm=dims, volume_cm3=ctns * per_ctn_cbm, carton_range=CartonRange(first, first + ctns - 1)))
        first += ctns
    pl = PackingList("PL-1", None, "CI-1", "PO-1042", "Seller", "OAKLINE / PO-1042", tuple(lines),
                     Totals(sum(l.cartons for l in lines), sum(l.stated_quantity for l in lines),
                            sum(l.net_g for l in lines), sum(l.gross_g for l in lines),
                            sum(l.volume_cm3 for l in lines)))
    assert packing.internal_checks(pl) == []


@given(st.integers(2, 300), st.integers(2, 48), st.sampled_from([-1, 1]))
def test_one_carton_more_or_less_is_always_caught(ctns, per, delta):
    good = copy.deepcopy(load_json("bda/pl_fsly_260918.result.json"))
    li = good["inference_result"]["line_items"][0]
    li.update(cartons=str(ctns + delta), units_per_carton=str(per), quantity=str(ctns * per))
    p = packing.from_extraction(bda.normalize(good))
    assert any(c.code == "carton_math" and c.path == "line_items[0].quantity" for c in p.checks)
