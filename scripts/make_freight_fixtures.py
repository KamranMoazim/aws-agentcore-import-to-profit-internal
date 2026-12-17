"""Write the running example's freight quote and Bluewater Freight's two bills for SHP-1042, and
what BDA would return for the bills.

The quote (Sep 15) prices a 40HC from Yantian to Newark at $4,200.00 all in, with two chassis
days. The freight bill (Dec 28) is $4,485.00: the chassis ran four days, and origin terminal
handling ($195.00) is on it although the PO is FOB Yantian, so that is the factory's. Demurrage
and detention come on a bill of their own (Jan 8): demurrage as the terminal's dates give it,
detention for three days where the dates give two.

Amounts are illustrative. The BDA results are hand-made in the shape of a real one.

    python scripts/make_freight_fixtures.py
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOX = "ONEU7039187"
HBL = "BWFNYC2611087"

QUOTE = {
    "forwarder": "Bluewater Freight", "lane": "CNYTN-USNWK", "containerType": "40HC", "currency": "USD",
    "validFrom": "2026-09-15", "validTo": "2026-11-30",
    "lines": [
        {"code": "ocean_freight", "amount": "2650.00", "basis": "container"},
        {"code": "bunker", "amount": "370.00", "basis": "container"},
        {"code": "dest_thc", "amount": "395.00", "basis": "container"},
        {"code": "documentation", "amount": "65.00", "basis": "bl"},
        {"code": "customs_entry", "amount": "145.00", "basis": "entry"},
        {"code": "isf", "amount": "35.00", "basis": "bl"},
        {"code": "drayage", "amount": "450.00", "basis": "container"},
        {"code": "chassis", "amount": "45.00", "basis": "day", "days": 2},
    ],
    "_note": "Illustrative rate confirmation for the running example, not a real quote.",
}

FREIGHT_BILL = [
    # description, container, quantity, unit
    ("Ocean Freight 40HC Yantian - Newark", BOX, "1", "2650.00"),
    ("BAF (bunker adjustment)", BOX, "1", "370.00"),
    ("Origin THC Yantian", BOX, "1", "195.00"),
    ("Destination THC Newark", BOX, "1", "395.00"),
    ("Documentation / D/O fee", "", "1", "65.00"),
    ("Customs entry", "", "1", "145.00"),
    ("ISF filing", "", "1", "35.00"),
    ("Drayage Port Newark to Edison NJ", BOX, "1", "450.00"),
    ("Chassis", BOX, "4 days", "45.00"),
]

FREE_TIME_BILL = [
    ("Demurrage (terminal, Port Newark)", BOX, "2 days", "150.00"),
    ("Detention / per diem (carrier)", BOX, "3 days", "125.00"),
]


def _qty(text: str) -> Decimal:
    return Decimal(text.split()[0])


def bill(number: str, date: str, rows: list[tuple]) -> dict:
    lines, total = [], Decimal(0)
    for desc, box, qty, unit in rows:
        amount = _qty(qty) * Decimal(unit)
        total += amount
        lines.append({"description": desc, "container_number": box, "quantity": qty, "unit_price": unit,
                      "amount": f"{amount:.2f}"})
    return {"vendor_name": "Bluewater Freight", "invoice_number": number, "invoice_date": date,
            "bl_number": HBL, "reference": "SHP-1042 / PO-1042, PO-1043", "currency": "USD",
            "line_items": lines, "total_amount": f"{total:.2f}",
            "_note": "Illustrative forwarder invoice for the running example. Not a real bill."}


def _explain(value, top):
    if isinstance(value, dict):
        return {k: _explain(v, top + 0.01 * i) for i, (k, v) in enumerate(value.items())}
    if isinstance(value, list):
        return [_explain(v, top + 0.02 * i) for i, v in enumerate(value)]
    return {"success": True, "confidence": 0.95,
            "geometry": [{"page": 1, "boundingBox": {"width": 0.15, "height": 0.014, "left": 0.1,
                                                     "top": round(min(top, 0.95), 3)}}],
            "value": value}


def bda_result(doc: dict) -> dict:
    inference = {k: v for k, v in doc.items() if not k.startswith("_")}
    return {"matched_blueprint": {"arn": "arn:aws:bedrock:us-east-1:111122223333:blueprint/forwarder-invoice",
                                  "name": "truemargin-forwarder-invoice", "confidence": 0.93},
            "document_class": {"type": "Freight forwarder invoice"},
            "split_document": {"page_indices": [0]},
            "inference_result": inference,
            "explainability_info": [_explain(inference, 0.05)]}


def main() -> None:
    (ROOT / "tests/fixtures/example/freight_quote_bwf.json").write_text(json.dumps(QUOTE, indent=2) + "\n")
    for name, number, date, rows in (("fwd_bwf_4471", "BWF-INV-26-4471", "Dec 28, 2026", FREIGHT_BILL),
                                     ("fwd_bwf_0009", "BWF-INV-27-0009", "Jan 8, 2027", FREE_TIME_BILL)):
        doc = bill(number, date, rows)
        (ROOT / f"tests/fixtures/example/{name}.json").write_text(json.dumps(doc, indent=2) + "\n")
        (ROOT / f"tests/fixtures/bda/{name}.result.json").write_text(json.dumps(bda_result(doc), indent=2) + "\n")


if __name__ == "__main__":
    main()
