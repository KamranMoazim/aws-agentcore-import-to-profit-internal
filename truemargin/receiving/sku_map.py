"""Supplier item code to Oakline SKU, for the running example only.

STUB for day 4. Day 4 builds the real mapping (master.sku_mapping: exact confirmed matches
first, pgvector suggestions a person confirms once, units of measure). Until it lands, the
four items in the running example map through this fixed table, one supplier item to one
SKU, one piece to one unit. Replace `sku_for` and `item_for` with day 4's lookup; nothing
else in receiving needs to change.
"""
from __future__ import annotations

STUB: dict[tuple[str, str], str] = {
    ("FSLY", "LY-ST-0458"): "OAK-SIDE-NAT",
    ("FSLY", "LY-LP-2210"): "LAMP-CER-SAGE",
    ("DGBW", "BW-TH-13017"): "THROW-LIN-130",
    ("DGBW", "BW-TH-15020"): "THROW-LIN-150",
}
_BY_SKU = {sku: key for key, sku in STUB.items()}


def sku_for(supplier_code: str, item_code: str) -> str | None:
    """Oakline's SKU for a supplier's item code, or None if it is not mapped yet."""
    return STUB.get((supplier_code.strip().upper(), item_code.strip().upper()))


def item_for(sku: str) -> tuple[str, str] | None:
    """(supplier code, supplier item code) for one of our SKUs."""
    return _BY_SKU.get(sku.strip().upper())
