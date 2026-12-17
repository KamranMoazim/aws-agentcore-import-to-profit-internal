"""Write the recorded USITC HTS replies the tests read (tests/fixtures/usitc/).

They follow the shape of the public HTS export (htsno, indent, description, general, special,
other, units, footnotes), trimmed to the lines the running example needs. They are not captures:
hts.usitc.gov was not reachable from the build environment. Rates are illustrative and dated
(as configured for the example in October 2026); the broker's classification and CBP's
schedule on the day of entry govern.

    python scripts/make_usitc_fixtures.py
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "usitc"
NOTE = ("Hand-written in the HTS export shape for tests; not a live capture. Rates illustrative, "
        "as configured for the running example in October 2026.")


def art(htsno, indent, description, general="", special="", other="", units=(), footnotes=()):
    return {"htsno": htsno, "indent": str(indent), "description": description, "superior": None,
            "units": list(units), "general": general, "special": special, "other": other,
            "footnotes": [{"columns": ["general"], "value": f, "type": "endnote"} for f in footnotes],
            "quotaQuantity": "", "additionalDuties": ""}


EXPORTS = {
    "export_9403": [
        art("9403", 0, "Other furniture and parts thereof:"),
        art("9403.60", 1, "Other wooden furniture:"),
        art("9403.60.40", 2, "Designed for motor vehicle use", "Free", "", "40%", ("No.",)),
        art("9403.60.80", 2, "Other", "Free", "", "40%", (), ("See 9903.88.03.",)),
        art("", 3, "Other:"),
        art("9403.60.8081", 4, "Other", "", "", "", ("No.",)),
    ],
    "export_9405": [
        art("9405", 0, "Luminaires and lighting fittings including searchlights and spotlights and parts thereof:"),
        art("", 1, "Electric table, desk, bedside or floor-standing luminaires:"),
        art("9405.21", 2, "Designed for use solely with light-emitting diode (LED) light sources:"),
        art("9405.21.60", 3, "Other", "3.9%", "Free (A,AU,BH,CL,CO,D,E,IL,JO,KR,MA,OM,P,PA,PE,S,SG)", "45%",
            (), ("See 9903.88.03.",)),
        art("9405.21.6000", 4, "Other", "", "", "", ("No.",)),
    ],
    "export_6301": [
        art("6301", 0, "Blankets and traveling rugs:"),
        art("6301.90", 1, "Other blankets and traveling rugs:"),
        art("6301.90.00", 2, "Other blankets and traveling rugs", "7.5%", "Free (AU,BH,CL,CO,D,E,IL,JO,KR,MA,OM,P,PA,PE,S,SG)",
            "40%", (), ("See 9903.88.15.",)),
        art("6301.90.0030", 3, "Of flax (linen)", "", "", "", ("No.", "kg")),
    ],
}


def main() -> list[Path]:
    OUT.mkdir(parents=True, exist_ok=True)
    written = []
    for name, records in EXPORTS.items():
        p = OUT / f"{name}.json"
        p.write_text(json.dumps({"_note": NOTE, "body": records}, indent=1) + "\n")
        written.append(p)
    p = OUT / "not_hts.json"
    p.write_text(json.dumps({"_note": NOTE, "body": {"error": "Service unavailable"}}, indent=1) + "\n")
    written.append(p)
    return written


if __name__ == "__main__":
    for p in main():
        print(p)
