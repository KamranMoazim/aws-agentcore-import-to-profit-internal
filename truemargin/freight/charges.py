"""What is on a forwarder's invoice, and who should be paying for it.

A forwarder bills one shipment in many lines, and the lines come from different places:

* **Origin**: trucking to the port, export clearance, origin terminal handling (OTHC), loading.
* **Main leg**: ocean freight, the bunker (fuel) surcharge, peak season or rate increases.
* **Destination**: destination terminal handling (DTHC), the delivery order and documents,
  drayage (the truck from the terminal to the warehouse), the chassis it rides on, pier fees.
* **Customs**: the broker's entry fee, the ISF filing. Duty itself is the 7501's (day 8): a
  forwarder that advances it puts it on the bill too, and that line is not freight.
* **Free time**: demurrage and detention when the box stayed too long (day 6).

Each charge maps to one of the Incoterms costs in `truemargin.incoterms`, so the PO's term says
who pays it. Under FOB Yantian, the origin charges are the factory's: a forwarder that bills
the importer for origin THC is billing the wrong party.

Each charge also says how day 10 spreads it over the units: by volume for anything that moves
the box, by value for insurance and the value-based fees, by entry line for the broker's fee.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from truemargin import incoterms
from truemargin.incoterms import Cost, Party

GROUPS = ("origin", "main", "destination", "customs", "free_time", "duty")
BASES = ("container", "bl", "entry", "day", "shipment", "percent")
ALLOCATIONS = ("volume", "value", "weight", "quantity", "exact", "entry_line")


@dataclass(frozen=True)
class Charge:
    code: str
    name: str
    group: str
    cost: Cost
    basis: str                # how a forwarder usually prices it
    allocation: str           # how day 10 spreads it over the units
    pattern: str              # matched against the bill's description, case-insensitive

    def matches(self, text: str) -> bool:
        return re.search(self.pattern, text, re.I) is not None


# Order matters: the first match wins, so the narrow patterns come before the broad ones.
CHARGES: tuple[Charge, ...] = (
    Charge("demurrage", "Demurrage", "free_time", Cost.DESTINATION_DELIVERY, "day", "volume", r"demurrage"),
    Charge("detention", "Detention (per diem)", "free_time", Cost.DESTINATION_DELIVERY, "day", "volume",
           r"detention|per\s*diem"),
    Charge("duty_advanced", "Duty and fees advanced", "duty", Cost.IMPORT_CLEARANCE, "shipment", "exact",
           r"\bduty\b|\bduties\b|\bMPF\b|\bHMF\b|merchandise processing|harbou?r maintenance"),
    Charge("origin_thc", "Origin terminal handling", "origin", Cost.ORIGIN_LOADING_ON_BOARD, "container", "volume",
           r"origin\s+(thc|terminal)|\bOTHC\b|load(ing)?\s+port\s+thc"),
    Charge("origin_trucking", "Origin trucking", "origin", Cost.ORIGIN_DELIVERY, "container", "volume",
           r"origin\s+(trucking|haulage|pick\s*-?up)|pre-?carriage"),
    Charge("export_clearance", "Export clearance", "origin", Cost.EXPORT_CLEARANCE, "bl", "volume",
           r"export\s+(clearance|declaration|customs)"),
    Charge("ocean_freight", "Ocean freight", "main", Cost.MAIN_CARRIAGE, "container", "volume",
           r"ocean\s+freight|sea\s+freight|\bO/F\b|base\s+rate"),
    Charge("bunker", "Bunker surcharge", "main", Cost.MAIN_CARRIAGE, "container", "volume",
           r"bunker|\bBAF\b|low\s+sulph|\bLSS\b|\bEBS\b|fuel"),
    Charge("peak_season", "Peak season or rate increase", "main", Cost.MAIN_CARRIAGE, "container", "volume",
           r"peak\s+season|\bPSS\b|\bGRI\b|rate\s+increase"),
    Charge("dest_thc", "Destination terminal handling", "destination", Cost.DESTINATION_UNLOADING, "container",
           "volume", r"dest\w*\.?\s+(thc|terminal)|\bDTHC\b|\bTHD\b"),
    Charge("documentation", "Documentation and delivery order", "destination", Cost.DESTINATION_UNLOADING, "bl",
           "volume", r"documentation|doc(ument)?s?\s+fee|delivery\s+order|\bD/O\b"),
    Charge("customs_entry", "Customs entry (broker fee)", "customs", Cost.IMPORT_CLEARANCE, "entry", "entry_line",
           r"customs\s+(entry|clearance|brokerage)|entry\s+fee|brokerage"),
    Charge("isf", "ISF filing", "customs", Cost.IMPORT_CLEARANCE, "bl", "entry_line",
           r"\bISF\b|importer\s+security\s+filing|10\s*\+\s*2"),
    Charge("chassis", "Chassis", "destination", Cost.DESTINATION_DELIVERY, "day", "volume", r"chassis"),
    Charge("pier_fee", "Pier and clean truck fees", "destination", Cost.DESTINATION_DELIVERY, "container", "volume",
           r"pier\s*pass|clean\s+truck|\bCTF\b|\bTMF\b"),
    Charge("drayage", "Drayage", "destination", Cost.DESTINATION_DELIVERY, "container", "volume",
           r"drayage|cartage|haulage|trucking|delivery\s+to"),
    Charge("insurance", "Cargo insurance", "main", Cost.INSURANCE, "percent", "value", r"insurance"),
)
BY_CODE = {c.code: c for c in CHARGES}


def classify(description: str) -> Charge | None:
    """The charge a bill line is, from its description. None: a person names it."""
    text = (description or "").strip()
    return next((c for c in CHARGES if c.matches(text)), None)


def payer(code: str, incoterm: str) -> Party | None:
    """Who pays this charge under the PO's Incoterm. Insurance under FOB is nobody's obligation:
    the buyer may insure, and pays for it if it does."""
    charge = BY_CODE[code]
    who = incoterms.get(incoterm).pays(charge.cost)
    if charge.cost is Cost.INSURANCE and who is None:
        return Party.BUYER
    return who


def sellers(code: str, terms: list[str]) -> bool:
    """True when every PO on the box puts this charge on the seller: the importer shouldn't be paying it."""
    return bool(terms) and all(payer(code, t) is Party.SELLER for t in terms)
