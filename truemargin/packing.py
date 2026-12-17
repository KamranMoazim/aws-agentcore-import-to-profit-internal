"""Packing lists: what is in each carton, what the cartons weigh, and how much room they take.

The commercial invoice says what was sold. The packing list says what was packed: carton
numbers, units per carton, net and gross weight, carton size and cubic metres. The forwarder
plans the container from it, the bill of lading copies its package count and gross weight,
the shipper's verified gross mass starts from it, customs examiners open cartons by its
numbers, and the warehouse counts against it. When the two disagree, the packing list is
usually the one that was written next to the goods.

This module reads a packing list from BDA fields and checks it on its own: does every line
add up, do the cartons multiply out, do the totals equal the lines. Checks across documents
(invoice, booking, container) are in ``truemargin.crosscheck``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from truemargin import measures
from truemargin.bda import Extraction
from truemargin.invoices import Check, parse_date, parse_quantity

# Packing lists round each carton's CBM to three decimals and then multiply by the carton count
# (0.2057 becomes 0.206, times 240 is 49.440, not 49.368). Allow that half-litre per carton,
# and half a litre for the last rounding.
VOLUME_SLACK_PER_CARTON_CM3 = 500
# Weights are printed to 0.1 kg at best; two printed figures may differ by rounding.
WEIGHT_SLACK_G = 100


@dataclass(frozen=True)
class CartonRange:
    first: int
    last: int

    @property
    def count(self) -> int:
        return self.last - self.first + 1


@dataclass(frozen=True)
class PackingLine:
    line_no: int
    item_code: str
    description: str
    cartons: int
    units_per_carton: int
    stated_quantity: int
    unit: str
    net_g: int
    gross_g: int
    carton_mm: tuple[int, int, int] | None
    volume_cm3: int
    carton_range: CartonRange | None = None

    @property
    def packed_quantity(self) -> int:
        """What the cartons hold: the count a warehouse will find."""
        return self.cartons * self.units_per_carton

    @property
    def volume_from_size_cm3(self) -> int | None:
        if self.carton_mm is None:
            return None
        return self.cartons * measures.carton_volume_cm3(self.carton_mm)


@dataclass(frozen=True)
class Totals:
    cartons: int | None
    quantity: int | None
    net_g: int | None
    gross_g: int | None
    volume_cm3: int | None


@dataclass(frozen=True)
class PackingList:
    number: str
    pl_date: date | None
    invoice_number: str
    po_number: str
    seller_name: str
    marks: str
    lines: tuple[PackingLine, ...]
    stated: Totals

    def by_item(self) -> dict[str, list[PackingLine]]:
        out: dict[str, list[PackingLine]] = {}
        for ln in self.lines:
            out.setdefault(ln.item_code, []).append(ln)
        return out

    @property
    def cartons(self) -> int:
        return sum(ln.cartons for ln in self.lines)

    @property
    def gross_g(self) -> int:
        return sum(ln.gross_g for ln in self.lines)

    @property
    def net_g(self) -> int:
        return sum(ln.net_g for ln in self.lines)

    @property
    def volume_cm3(self) -> int:
        """The cubic metres the factory printed per line, which is what the forwarder plans with."""
        return sum(ln.volume_cm3 for ln in self.lines)


@dataclass
class ParsedPackingList:
    packing_list: PackingList | None
    checks: list[Check] = field(default_factory=list)

    @property
    def errors(self) -> list[Check]:
        return [c for c in self.checks if c.severity == "error"]


def parse_carton_range(text: str | None) -> CartonRange | None:
    """'1-240', 'C/NO. 241-259', '33', '260 - 279' -> CartonRange. Refuses '9-3'."""
    if text is None or not text.strip():
        return None
    nums = re.findall(r"\d+", text)
    if len(nums) == 1:
        n = int(nums[0])
        return CartonRange(n, n)
    if len(nums) != 2:
        raise ValueError(f"carton numbers {text!r} are not a range")
    first, last = int(nums[0]), int(nums[1])
    if last < first:
        raise ValueError(f"carton numbers {text!r} run backwards")
    return CartonRange(first, last)


# ---- from BDA fields to a packing list -----------------------------------------------------

def from_extraction(ex: Extraction) -> ParsedPackingList:
    checks: list[Check] = []
    weight_unit = (ex.get("weight_unit") or "KG").strip() or "KG"
    size_unit = (ex.get("dimension_unit") or "CM").strip() or "CM"

    def read(path: str, parser, required: bool = True, **kw):
        raw = ex.get(path)
        try:
            value = parser(raw, **kw)
        except ValueError as e:
            checks.append(Check("unreadable_value", "error", str(e), path))
            return None
        if value is None and required:
            checks.append(Check("missing_field", "error", f"{path} was not found", path))
        return value

    for req in ("packing_list_number", "seller_name"):
        if not ex.get(req):
            checks.append(Check("missing_field", "error", f"{req} was not found", req))
    try:
        pl_date = parse_date(ex.get("packing_list_date"))
    except ValueError as e:
        pl_date = None
        checks.append(Check("unreadable_date", "warning", str(e), "packing_list_date"))

    lines: list[PackingLine] = []
    rows = ex.items("line_items")
    if not rows:
        checks.append(Check("no_lines", "error", "no packing lines were found", "line_items"))
    for i, row in enumerate(rows):
        base = f"line_items[{i}]"
        cartons = read(f"{base}.cartons", parse_quantity)
        per = read(f"{base}.units_per_carton", parse_quantity)
        qty = read(f"{base}.quantity", parse_quantity)
        net = read(f"{base}.net_weight", measures.parse_weight, default_unit=weight_unit)
        gross = read(f"{base}.gross_weight", measures.parse_weight, default_unit=weight_unit)
        vol = read(f"{base}.volume", measures.parse_volume)
        size = read(f"{base}.carton_size", measures.parse_dimensions, required=False, default_unit=size_unit)
        rng = read(f"{base}.carton_numbers", parse_carton_range, required=False)
        if None in (cartons, per, qty, net, gross, vol):
            continue
        if cartons <= 0 or per <= 0:
            checks.append(Check("unreadable_value", "error", f"{base}: cartons and units per carton must be positive",
                                f"{base}.cartons"))
            continue
        lines.append(PackingLine(
            line_no=i + 1, item_code=(row.get("item_code") or "").strip(), description=row.get("description") or "",
            cartons=cartons, units_per_carton=per, stated_quantity=qty, unit=(row.get("unit") or "").upper(),
            net_g=net, gross_g=gross, carton_mm=size, volume_cm3=vol, carton_range=rng))

    stated = Totals(
        cartons=read("total_cartons", parse_quantity),
        quantity=read("total_quantity", parse_quantity, required=False),
        net_g=read("total_net_weight", measures.parse_weight, required=False, default_unit=weight_unit),
        gross_g=read("total_gross_weight", measures.parse_weight, default_unit=weight_unit),
        volume_cm3=read("total_volume", measures.parse_volume))

    for path in ex.review_paths:
        f = ex.field(path)
        checks.append(Check("low_confidence", "error" if f and f.critical else "warning",
                            f"{path} read with confidence {f.confidence if f else None}", path))

    if not ex.get("packing_list_number"):
        return ParsedPackingList(None, checks)
    pl = PackingList(
        number=ex.get("packing_list_number").strip(), pl_date=pl_date,
        invoice_number=(ex.get("invoice_number") or "").strip(), po_number=(ex.get("po_number") or "").strip().upper(),
        seller_name=ex.get("seller_name") or "", marks=" ".join((ex.get("shipping_marks") or "").split()),
        lines=tuple(lines), stated=stated)
    checks.extend(internal_checks(pl))
    return ParsedPackingList(pl, checks)


# ---- a packing list on its own ------------------------------------------------------------

def internal_checks(pl: PackingList) -> list[Check]:
    out: list[Check] = []
    for ln in pl.lines:
        path = f"line_items[{ln.line_no - 1}]"
        if ln.packed_quantity != ln.stated_quantity:
            out.append(Check(
                "carton_math", "error",
                f"{ln.item_code}: {ln.cartons} cartons x {ln.units_per_carton} = {ln.packed_quantity}, "
                f"but the quantity column says {ln.stated_quantity}. Either cartons are missing from the "
                f"list, or the quantity was copied from the invoice instead of counted",
                f"{path}.quantity"))
        if ln.carton_range and ln.carton_range.count != ln.cartons:
            out.append(Check(
                "carton_numbers", "error",
                f"{ln.item_code}: cartons {ln.carton_range.first}-{ln.carton_range.last} are "
                f"{ln.carton_range.count} cartons, the line says {ln.cartons}", f"{path}.carton_numbers"))
        if ln.net_g > ln.gross_g:
            out.append(Check(
                "net_over_gross", "error",
                f"{ln.item_code}: net {measures.kg(ln.net_g)} is more than gross {measures.kg(ln.gross_g)}; "
                "gross includes the packing, so it can never be lower", f"{path}.net_weight"))
        from_size = ln.volume_from_size_cm3
        if from_size is not None:
            slack = ln.cartons * VOLUME_SLACK_PER_CARTON_CM3 + VOLUME_SLACK_PER_CARTON_CM3
            if abs(from_size - ln.volume_cm3) > slack:
                l, w, h = (d / 10 for d in ln.carton_mm)
                out.append(Check(
                    "volume_vs_carton_size", "warning",
                    f"{ln.item_code}: {ln.cartons} cartons of {l:g}x{w:g}x{h:g} cm are "
                    f"{measures.cbm(from_size)}, the line says {measures.cbm(ln.volume_cm3)}",
                    f"{path}.volume"))
    out.extend(_carton_sequence(pl))
    out.extend(_totals(pl))
    if pl.po_number and pl.marks and pl.po_number not in pl.marks.upper().replace(" ", ""):
        out.append(Check("marks_without_po", "warning",
                         f"shipping marks {pl.marks!r} do not carry {pl.po_number}; in a consolidated "
                         "container the warehouse sorts cartons by their marks", "shipping_marks"))
    return out


def _carton_sequence(pl: PackingList) -> list[Check]:
    ranges = sorted([(ln.carton_range.first, ln.carton_range.last, ln) for ln in pl.lines if ln.carton_range],
                    key=lambda r: (r[0], r[1]))
    out: list[Check] = []
    for (a_first, a_last, a), (b_first, b_last, b) in zip(ranges, ranges[1:]):
        if b_first <= a_last:
            out.append(Check("carton_numbers_overlap", "error",
                             f"cartons {b_first}-{min(a_last, b_last)} are numbered on both "
                             f"{a.item_code} and {b.item_code}", f"line_items[{b.line_no - 1}].carton_numbers"))
        elif b_first > a_last + 1:
            out.append(Check("carton_numbers_gap", "warning",
                             f"no line lists cartons {a_last + 1}-{b_first - 1}",
                             f"line_items[{b.line_no - 1}].carton_numbers"))
    if ranges and ranges[0][0] != 1:
        out.append(Check("carton_numbers_gap", "warning", f"carton numbers start at {ranges[0][0]}, not 1",
                         "line_items[0].carton_numbers"))
    return out


def _totals(pl: PackingList) -> list[Check]:
    out: list[Check] = []
    s = pl.stated
    if s.cartons is not None and s.cartons != pl.cartons:
        out.append(Check("total_cartons", "error",
                         f"lines add up to {pl.cartons} cartons, the total says {s.cartons}", "total_cartons"))
    listed = sum(ln.stated_quantity for ln in pl.lines)
    if s.quantity is not None and s.quantity != listed:
        out.append(Check("total_quantity", "error",
                         f"the quantity column adds up to {listed}, the total says {s.quantity}", "total_quantity"))
    for code, sev, stated, actual, path in (
            ("total_gross_weight", "error", s.gross_g, pl.gross_g, "total_gross_weight"),
            ("total_net_weight", "warning", s.net_g, pl.net_g, "total_net_weight")):
        if stated is not None and abs(stated - actual) > WEIGHT_SLACK_G:
            hint = (" The difference is a multiple of 9, the mark of two digits swapped."
                    if measures.looks_transposed(stated, actual, 100) else "")
            out.append(Check(code, sev, f"lines add up to {measures.kg(actual)}, the total says "
                                        f"{measures.kg(stated)}.{hint}", path))
    if s.volume_cm3 is not None and abs(s.volume_cm3 - pl.volume_cm3) > 1000 * max(1, len(pl.lines)):
        out.append(Check("total_volume", "warning",
                         f"lines add up to {measures.cbm(pl.volume_cm3)}, the total says {measures.cbm(s.volume_cm3)}",
                         "total_volume"))
    return out
