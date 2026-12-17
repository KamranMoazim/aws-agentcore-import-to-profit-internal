"""Checks across documents: the invoice against its packing list, and every packing list of a
shipment against the container that was booked.

Each document can be right on its own and still disagree with the others. The usual meanings:

* invoice quantity > packed quantity: a short shipment billed in full, or a quantity copied
  from the PO onto both documents before the goods were counted;
* packed quantity > invoiced: free spares or replacements nobody declared, which customs
  treats as undeclared goods;
* an item on one and not the other: a mixed-up carton or a missing line, both found on the
  dock if nobody finds them on paper;
* packed volume well above the booking: the container booked may be too small, or the
  booking was made from estimates and must be corrected before the bill of lading is drafted.

Pure functions. Nothing here reads a database or calls AWS.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from truemargin import containers, measures
from truemargin.invoices import Check, CommercialInvoice
from truemargin.packing import PackingList

# Booking figures are estimates made before the goods were packed. Beyond this, the forwarder
# needs the corrected figures before the bill of lading and the VGM are filed.
BOOKING_TOLERANCE_BP = 500      # 5%


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


# ---- invoice against packing list ------------------------------------------------------------

def invoice_vs_packing_list(inv: CommercialInvoice, pl: PackingList) -> list[Check]:
    out: list[Check] = []
    if pl.invoice_number and _norm(pl.invoice_number) != _norm(inv.invoice_number):
        out.append(Check("pl_invoice_differs", "error",
                         f"packing list {pl.number} refers to invoice {pl.invoice_number}, not {inv.invoice_number}",
                         "invoice_number"))
    if pl.po_number and inv.po_number and _norm(pl.po_number) != _norm(inv.po_number):
        out.append(Check("pl_po_differs", "error",
                         f"packing list is for {pl.po_number}, the invoice for {inv.po_number}", "po_number"))
    if pl.seller_name and _letters(pl.seller_name) != _letters(inv.seller_name):
        out.append(Check("pl_seller_differs", "error",
                         f"packing list is from {pl.seller_name!r}, the invoice from {inv.seller_name!r}", "seller_name"))

    invoiced: dict[str, int] = {}
    for ln in inv.lines:
        invoiced[ln.item_code] = invoiced.get(ln.item_code, 0) + ln.quantity
    packed_lines = pl.by_item()
    for code, qty in invoiced.items():
        lines = packed_lines.get(code)
        if not lines:
            out.append(Check("not_packed", "error",
                             f"{code}: {qty} invoiced, not on the packing list", "line_items"))
            continue
        packed = sum(ln.packed_quantity for ln in lines)
        listed = sum(ln.stated_quantity for ln in lines)
        if packed != qty:
            copied = " The packing list's quantity column agrees with the invoice; its cartons don't." \
                if listed == qty else ""
            out.append(Check("invoiced_vs_packed", "error",
                             f"{code}: {qty} invoiced, {packed} packed "
                             f"({' + '.join(f'{ln.cartons} x {ln.units_per_carton}' for ln in lines)}).{copied}",
                             f"line_items[{lines[0].line_no - 1}].quantity"))
        elif listed != qty:
            out.append(Check("pl_quantity_typo", "warning",
                             f"{code}: cartons hold {packed} as invoiced, but the quantity column says {listed}",
                             f"line_items[{lines[0].line_no - 1}].quantity"))
    for code, lines in packed_lines.items():
        if code not in invoiced:
            out.append(Check("packed_not_invoiced", "error",
                             f"{code}: {sum(ln.packed_quantity for ln in lines)} packed, not on the invoice; goods "
                             "in the container that the invoice does not declare", f"line_items[{lines[0].line_no - 1}]"))
    return out


def _letters(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalpha())


# ---- every packing list of a shipment against the container booked ----------------------------

@dataclass(frozen=True)
class Booking:
    shipment_ref: str
    container_type: str
    container_count: int
    po_numbers: tuple[str, ...]
    booked_packages: int | None = None
    booked_gross_g: int | None = None
    booked_volume_cm3: int | None = None


@dataclass(frozen=True)
class LoadReport:
    shipment_ref: str
    packages: int
    gross_g: int
    net_g: int
    volume_cm3: int
    fill: containers.Fill
    missing_po_numbers: tuple[str, ...]
    checks: tuple[Check, ...]

    def as_json(self) -> dict:
        f = self.fill
        return {
            "shipmentRef": self.shipment_ref,
            "container": f"{f.count} x {f.container.code}",
            "packages": self.packages,
            "grossKg": str(_kg(self.gross_g)), "netKg": str(_kg(self.net_g)),
            "volumeCbm": measures.cbm(self.volume_cm3).split()[0].replace(",", ""),
            "volumeUsedPct": str(f.volume_pct), "roadLimitUsedPct": str(f.weight_pct),
            "vgmEstimateKg": str(_kg(f.vgm_estimate_g)),
            "smallestThatFits": containers.smallest_that_fits(self.volume_cm3, self.gross_g),
            "waitingFor": list(self.missing_po_numbers),
            "checks": [{"code": c.code, "severity": c.severity, "message": c.message} for c in self.checks],
        }


def _kg(g: int) -> Decimal:
    return (Decimal(g) / 1000).quantize(Decimal("0.1"))


def load_check(booking: Booking, packing_lists: list[PackingList]) -> LoadReport:
    """Add up every packing list in the shipment and hold the sum against the box and the booking."""
    have = {pl.po_number for pl in packing_lists}
    missing = tuple(p for p in booking.po_numbers if p not in have)
    packages = sum(pl.cartons for pl in packing_lists)
    gross = sum(pl.gross_g for pl in packing_lists)
    net = sum(pl.net_g for pl in packing_lists)
    volume = sum(pl.volume_cm3 for pl in packing_lists)
    f = containers.fill(booking.container_type, volume, gross, booking.container_count)
    box = f.container
    n = booking.container_count
    label = f"{n} x {box.code}"
    out: list[Check] = []
    if missing:
        out.append(Check("waiting_for_packing_list", "warning",
                         f"no packing list yet for {', '.join(missing)}; the load is not complete"))

    if volume > box.internal_cm3 * n:
        out.append(Check("over_container_volume", "error",
                         f"{measures.cbm(volume)} of cartons cannot fit in {label} "
                         f"({measures.cbm(box.internal_cm3 * n)} inside)"))
    elif volume > box.loadable_cm3 * n:
        out.append(Check("over_loadable_volume", "warning",
                         f"{measures.cbm(volume)} is above the {measures.cbm(box.loadable_cm3 * n)} usually loadable "
                         f"in {label}; ask the forwarder for a load plan before the cargo is released"))
    if gross > box.max_payload_g * n:
        out.append(Check("over_max_payload", "error",
                         f"{measures.kg(gross)} is more than {label} may carry ({measures.kg(box.max_payload_g * n)})"))
    elif gross > box.road_limit_g * n:
        out.append(Check("over_road_limit", "warning",
                         f"{measures.kg(gross)} is above about {measures.kg(box.road_limit_g * n)}, the usual US road "
                         "limit without an overweight permit; expect a tri-axle chassis or a transload fee"))

    if not missing:
        for code, booked, actual, fmt, unit in (
                ("booked_packages_differ", booking.booked_packages, packages, str, "packages"),
                ("booked_weight_differs", booking.booked_gross_g, gross, measures.kg, ""),
                ("booked_volume_differs", booking.booked_volume_cm3, volume, measures.cbm, "")):
            if booked is None:
                continue
            if code == "booked_packages_differ":
                differs = booked != actual
            else:
                differs = abs(actual - booked) * 10000 > booked * BOOKING_TOLERANCE_BP
            if differs:
                pct = (actual - booked) * 100 / booked if booked else 0
                out.append(Check(code, "warning",
                                 f"booked {fmt(booked)}{' ' + unit if unit else ''}, packed {fmt(actual)}"
                                 f"{' ' + unit if unit else ''} ({pct:+.1f}%); send the forwarder the packing "
                                 "list figures before the bill of lading is drafted"))
    return LoadReport(booking.shipment_ref, packages, gross, net, volume, f, missing, tuple(out))
