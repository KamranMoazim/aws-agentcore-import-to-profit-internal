import json

import pytest

from tests.conftest import load_json
from truemargin import bda


def test_blueprint_is_a_valid_bda_custom_schema():
    bp = bda.load_blueprint("commercial_invoice")
    assert bp["$schema"].startswith("http://json-schema.org/draft-07")
    assert bp["class"] == "Commercial invoice" and bp["type"] == "object"

    def leaves(props, defs):
        for name, spec in props.items():
            if "$ref" in spec:
                yield from leaves(defs[spec["$ref"].rsplit("/", 1)[-1]]["properties"], defs)
            elif spec.get("type") == "array":
                assert spec["instruction"]
                yield from leaves(defs[spec["items"]["$ref"].rsplit("/", 1)[-1]]["properties"], defs)
            else:
                yield name, spec

    found = list(leaves(bp["properties"], bp["definitions"]))
    assert len(found) >= 25
    for name, spec in found:
        assert spec["type"] in {"string", "number", "integer", "boolean"}, name
        assert spec["inferenceType"] in {"explicit", "inferred"}, name
        assert spec["instruction"].strip(), name


def test_money_fields_come_back_as_text_never_numbers():
    bp = bda.load_blueprint("commercial_invoice")
    line = bp["definitions"]["LineItem"]["properties"]
    for name in ("quantity", "unit_price", "amount"):
        assert line[name]["type"] == "string"
    for name in ("total_amount", "deposit_received", "balance_due"):
        assert bp["properties"][name]["type"] == "string"


def test_normalize_flattens_values_with_page_and_box():
    ex = bda.normalize(load_json("bda/ci_fsly_260918.result.json"))
    assert ex.blueprint == "truemargin-commercial-invoice" and ex.blueprint_confidence == 0.96
    f = ex.field("line_items[1].unit_price")
    assert f.value == "22.00" and f.page == 1 and f.confidence == 0.95
    assert 0 <= f.bbox.left <= 1 and f.bbox.width > 0
    assert ex.items("line_items")[0]["item_code"] == "LY-ST-0458"
    assert ex.get("bank.swift_code") == "PRDBCNSZXXX"


def test_account_number_keeps_only_last_four():
    ex = bda.normalize(load_json("bda/ci_fsly_260918.result.json"))
    assert ex.get("bank.account_number") == "****4587"
    assert all("6230" not in (f.value or "") for f in ex.fields)


def test_low_confidence_marks_review():
    ex = bda.normalize(load_json("bda/ci_dgbw_bw261107.result.json"))
    assert ex.review_paths == ["line_items[1].hs_code"]
    assert not ex.field("line_items[1].hs_code").critical
    assert ex.field("line_items[0].unit_price").critical
    assert ex.field("bank.swift_code").critical


def test_critical_threshold_is_stricter():
    f = bda.Field("total_amount", "1.00", 0.75, 1, None)
    g = bda.Field("port_of_loading", "Yantian", 0.75, 1, None)
    assert f.needs_review and not g.needs_review
    assert not bda.Field("hs_code", "", None, None, None).needs_review


def test_missing_explainability_is_review_not_a_crash():
    ex = bda.normalize({"inference_result": {"invoice_number": "X1"}})
    assert ex.field("invoice_number").needs_review


def test_not_matched_raises():
    with pytest.raises(bda.NotMatched):
        bda.normalize({"matched_blueprint": None})


def test_job_metadata_paths():
    paths = bda.custom_output_paths(load_json("bda/job_metadata.json"))
    assert paths[0][0] == "MATCH" and paths[0][1].endswith("custom_output/0/result.json")
