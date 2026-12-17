"""Write the running example's entry summary (CBP Form 7501) and what BDA would return for it.

SHP-1042 enters at Newark on 2026-12-02. The broker files one 7501 for both POs: three lines,
one per HTS number, the side tables and lamps with Section 301 rows, the throws at the CBP
certified rate for the export date (7.1520 yuan to the dollar). Every figure on it adds up, the
way a broker's form does; the tests then break one figure at a time.

Rates and the filer code are illustrative, not a real entry or a ruling. The BDA result is
hand-made in the shape of a real one (inference_result plus explainability_info).

    python scripts/make_entry_summary_fixtures.py
"""
from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CERTIFIED_CNY = Decimal("7.1520")


def cents(d: Decimal) -> Decimal:
    return d.quantize(Decimal("0.01"), ROUND_HALF_UP)


def dollars(d: Decimal) -> Decimal:
    return d.quantize(Decimal(1), ROUND_HALF_UP)


LINES = [
    # line, description, goods number, value, [(number, rate percent text)], quantity
    (1, "WOODEN FURNITURE, SIDE TABLES (OAK)", "9403.60.8081", Decimal("11640"),
     [("9903.88.03", "25%"), ("9403.60.8081", "Free")], "240 NO"),
    (2, "CERAMIC TABLE LAMPS, ELECTRIC", "9405.21.6000", Decimal("2200"),
     [("9903.88.03", "25%"), ("9405.21.6000", "3.9%")], "100 NO"),
    (3, "LINEN THROWS", "6301.90.0030", dollars(Decimal("44300") / CERTIFIED_CNY),
     [("9903.88.15", "7.5%"), ("6301.90.0030", "7.5%")], "600 NO"),
]


def pct(rate: str) -> Decimal:
    return Decimal(0) if rate == "Free" else Decimal(rate.rstrip("%"))


def build() -> dict:
    rows, duty_total, value_total = [], Decimal(0), Decimal(0)
    for line, desc, goods, value, tariffs in [(a, b, c, d, e) for a, b, c, d, e, _ in LINES]:
        qty = next(q for ln, *_, q in LINES if ln == line)
        for number, rate in tariffs:
            duty = cents(value * pct(rate) / 100)
            duty_total += duty
            is_goods = number == goods
            rows.append({"line_number": f"{line:03d}", "description": desc if not is_goods else "",
                         "hts_number": number, "net_quantity": qty if is_goods else "",
                         "entered_value": f"{value}" if is_goods else "", "rate": rate,
                         "duty": f"{duty:.2f}" if duty else ""})
        value_total += value
    mpf = cents(value_total * Decimal("0.3464") / 100)
    hmf = cents(value_total * Decimal("0.125") / 100)
    return {
        "entry_number": "XYZ-0421042-6", "entry_type": "01", "summary_date": "12/04/2026", "port_code": "4601",
        "entry_date": "12/02/2026", "importing_carrier": "MERIDIAN HARMONY", "mode_of_transport": "11",
        "country_of_origin": "CN", "import_date": "12/02/2026", "bl_number": "ONEYSZXF07316500",
        "exporting_country": "CN", "export_date": "10/28/2026", "foreign_port_of_lading": "57078",
        "port_of_unlading": "4601", "importer_number": "12-3456789AA", "reference_number": "SHP-1042",
        "importer_of_record": "OAKLINE HOME CO.", "tariff_rows": rows,
        "total_entered_value": f"{value_total}", "mpf": f"{mpf:.2f}", "hmf": f"{hmf:.2f}",
        "total_duty": f"{duty_total:.2f}", "total_other": f"{mpf + hmf:.2f}",
        "total": f"{duty_total + mpf + hmf:.2f}",
        "_note": "Illustrative 7501 for the running example: rates as configured for the example, "
                 "filer code and importer number made up. Not a real entry.",
    }


def _explain(value, top):
    if isinstance(value, dict):
        return {k: _explain(v, top + 0.01 * i) for i, (k, v) in enumerate(value.items())}
    if isinstance(value, list):
        return [_explain(v, top + 0.02 * i) for i, v in enumerate(value)]
    return {"success": True, "confidence": 0.95,
            "geometry": [{"page": 1, "boundingBox": {"width": 0.15, "height": 0.014, "left": 0.1,
                                                     "top": round(min(top, 0.95), 3)}}],
            "value": value}


def bda_result(form: dict) -> dict:
    inference = {k: v for k, v in form.items() if not k.startswith("_")}
    return {"matched_blueprint": {"arn": "arn:aws:bedrock:us-east-1:111122223333:blueprint/entry-summary",
                                  "name": "truemargin-entry-summary", "confidence": 0.94},
            "document_class": {"type": "Entry summary (CBP Form 7501)"},
            "split_document": {"page_indices": [0]},
            "inference_result": inference,
            "explainability_info": [_explain(inference, 0.05)]}


def main() -> None:
    form = build()
    (ROOT / "tests/fixtures/example/es_shp_1042.json").write_text(json.dumps(form, indent=2) + "\n")
    (ROOT / "tests/fixtures/bda/es_shp_1042.result.json").write_text(json.dumps(bda_result(form), indent=2) + "\n")


if __name__ == "__main__":
    main()
