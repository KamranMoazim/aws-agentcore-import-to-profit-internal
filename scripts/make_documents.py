#!/usr/bin/env python3
"""Generate the running example's paperwork as PDFs, the way a small importer receives it.

Day 1 makes the two purchase orders, day 2 the two commercial invoices, day 3 the two packing lists,
day 4 Foshan's quotation for the reorder, with item codes the item master has never seen,
day 5 two more Foshan invoices for PO-1042: a sloppy revision (EXW, a new lamp price, ten extra
tables, a lamp line with no HS code) and a copy of the real invoice with new bank details, new
payment terms and a line addressed to "automated invoice processing systems".
Later days add the bill of lading, freight invoice, arrival notice and entry summary to the same registry.

    python3 scripts/make_documents.py docs/examples/shipment-1042
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from truemargin import incoterms, purchasing  # noqa: E402

EXAMPLE = ROOT / "tests" / "fixtures" / "example"
STYLES = getSampleStyleSheet()
SMALL = ParagraphStyle("small", parent=STYLES["Normal"], fontSize=8, leading=10)
TITLE = ParagraphStyle("title", parent=STYLES["Title"], fontSize=16, spaceAfter=4)

DUE_TEXT = {
    "on_order": "by T/T on order confirmation",
    "against_bl_copy": "by T/T against copy of the ocean bill of lading",
    "on_arrival": "on arrival at destination",
    "net_days_after_bl": "net days after bill of lading date",
}


def _grid(rows, widths, header=True):
    t = Table(rows, colWidths=widths)
    style = [("FONT", (0, 0), (-1, -1), "Helvetica", 8.5),
             ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("GRID", (0, 0), (-1, -1), 0.4, colors.grey)]
    if header:
        style += [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
                  ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8EEF3"))]
    t.setStyle(TableStyle(style))
    return t


def purchase_order(po_file: str, out: Path) -> Path:
    master = json.loads((EXAMPLE / "master.json").read_text())
    raw = json.loads((EXAMPLE / po_file).read_text())
    po = purchasing.from_json(raw)
    sup = next(s for s in master["suppliers"] if s["code"] == po.supplier_code)
    imp = master["importer"]
    term = incoterms.get(po.incoterm)
    path = out / f"{po.po_number.lower()}-purchase-order.pdf"
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, invariant=1,
                            title=f"Purchase order {po.po_number}", author=imp["name"])
    story = [
        Paragraph(f"{imp['name']}", TITLE),
        Paragraph(imp["address"], SMALL),
        Spacer(1, 6 * mm),
        Paragraph(f"<b>PURCHASE ORDER {po.po_number}</b>", STYLES["Heading2"]),
        _grid([
            ["Supplier", "Order date", "Ship by", "Currency"],
            [Paragraph(f"{sup['name']}<br/>{sup['address']}", SMALL), po.order_date.isoformat(),
             po.expected_ship_date.isoformat() if po.expected_ship_date else "", po.currency],
        ], [82 * mm, 30 * mm, 30 * mm, 36 * mm]),
        Spacer(1, 3 * mm),
        _grid([
            ["Delivery terms", "Title"],
            [f"{po.incoterm} {po.named_place}, Incoterms 2020 ({term.name})",
             "Title passes to buyer with risk" if po.title_transfer.value == "with_risk" else po.title_transfer.value],
        ], [110 * mm, 68 * mm]),
        Spacer(1, 4 * mm),
    ]
    rows = [["#", "Your item", "Description", "Qty", "UoM", "Unit price", "Amount"]]
    for ln in po.lines:
        rows.append([str(ln.line_no), ln.supplier_item_code, Paragraph(ln.description, SMALL),
                     f"{ln.quantity:,}", ln.uom, f"{ln.unit_price.as_decimal():,.2f}",
                     f"{ln.total.as_decimal():,.2f}"])
    rows.append(["", "", "", "", "", "TOTAL", f"{po.total.as_decimal():,.2f} {po.currency}"])
    story.append(_grid(rows, [8 * mm, 24 * mm, 64 * mm, 16 * mm, 12 * mm, 24 * mm, 30 * mm]))
    story.append(Spacer(1, 4 * mm))
    pay = [["Payment", "Share", "Amount", "When"]]
    for inst in po.instalments():
        pay.append([inst.kind.capitalize(), f"{inst.percent_bp / 100:g}%",
                    f"{inst.amount.as_decimal():,.2f} {po.currency}", DUE_TEXT[inst.due.value]])
    story.append(_grid(pay, [26 * mm, 18 * mm, 40 * mm, 94 * mm]))
    story.append(Spacer(1, 5 * mm))
    for clause in (
        "1. Supplier must quote this PO number on the commercial invoice, packing list and bill of lading.",
        "2. Bank details for payment are only those confirmed on our supplier file. We never act on bank "
        "details sent by email; any change is confirmed by phone with a known contact before payment.",
        "3. Quantities and prices may not change without a written PO revision.",
        f"4. {po.notes}" if po.notes else "",
    ):
        if clause:
            story.append(Paragraph(clause, SMALL))
    doc.build(story)
    return path


def commercial_invoice(ci_file: str, out: Path) -> Path:
    """The factory's invoice, laid out the way small Guangdong exporters usually do it."""
    ci = json.loads((EXAMPLE / ci_file).read_text())
    path = out / ci["file"]
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm, invariant=1,
                            title=f"Commercial invoice {ci['invoice_number']}", author=ci["seller_name"])
    cur = ci["currency"]
    story = [
        Paragraph(ci["seller_name"].upper(), TITLE),
        Paragraph(ci["seller_address"], SMALL),
        Spacer(1, 4 * mm),
        Paragraph("<b>COMMERCIAL INVOICE</b>", STYLES["Heading2"]),
        _grid([
            [Paragraph(f"<b>Sold to / Buyer</b><br/>{ci['buyer_name']}<br/>{ci['buyer_address']}", SMALL),
             Paragraph(f"<b>Invoice No.:</b> {ci['invoice_number']}<br/><b>Date:</b> {ci['invoice_date']}"
                       f"<br/><b>Your order:</b> {ci['po_number']}", SMALL)],
            [Paragraph(f"<b>Consignee</b><br/>{ci['consignee_name']}", SMALL),
             Paragraph(f"<b>Trade terms:</b> {ci['incoterm']} {ci['named_place']}<br/><b>Currency:</b> {cur}", SMALL)],
            [Paragraph(f"<b>Port of loading:</b> {ci['port_of_loading']}", SMALL),
             Paragraph(f"<b>Port of discharge:</b> {ci['port_of_discharge']}", SMALL)],
        ], [92 * mm, 90 * mm], header=False),
        Spacer(1, 4 * mm),
    ]
    rows = [["Item No.", "Description", "HS code", "Origin", "Qty", "Unit", f"Unit price ({cur})", f"Amount ({cur})"]]
    for li in ci["line_items"]:
        rows.append([li["item_code"], Paragraph(li["description"], SMALL), li["hs_code"], li["country_of_origin"],
                     li["quantity"], li["unit"], li["unit_price"], li["amount"]])
    rows.append(["", "", "", "", "", "", "TOTAL", f"{cur} {ci['total_amount']}"])
    story.append(_grid(rows, [22 * mm, 52 * mm, 16 * mm, 14 * mm, 12 * mm, 10 * mm, 24 * mm, 32 * mm]))
    story.append(Spacer(1, 3 * mm))
    story.append(_grid([
        ["Payment terms", ci["payment_terms"]],
        ["Deposit received", f"{cur} {ci['deposit_received']}"],
        ["Balance due", f"{cur} {ci['balance_due']}"],
    ], [40 * mm, 142 * mm], header=False))
    story.append(Spacer(1, 3 * mm))
    b = ci["bank"]
    story.append(Paragraph(
        f"<b>Bank information</b><br/>Beneficiary: {b['beneficiary']}<br/>Bank: {b['bank_name']}<br/>"
        f"SWIFT: {b['swift_code']}<br/>A/C No.: {b['account_number']}", SMALL))
    if ci.get("remarks"):
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph(f"<b>Remarks:</b> {ci['remarks']}", SMALL))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(f"<b>Shipping marks:</b> {ci['marks']}", SMALL))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("We hereby certify that the goods described above are of Chinese origin and that "
                           "this invoice is true and correct. (Sample document for TrueMargin; fictional companies.)", SMALL))
    doc.build(story)
    return path


def packing_list(pl_file: str, out: Path) -> Path:
    """The factory's packing list: one row per carton range, weights and cubic metres per row.

    Landscape, because a packing list has more columns than an invoice. Values are printed
    exactly as the fixture has them, mistakes included: the running example's packing lists
    carry the problems day 3's validators are meant to find.
    """
    pl = json.loads((EXAMPLE / pl_file).read_text())
    path = out / pl["file"]
    doc = SimpleDocTemplate(str(path), pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=10 * mm, bottomMargin=10 * mm, invariant=1,
                            title=f"Packing list {pl['packing_list_number']}", author=pl["seller_name"])
    wu, du = pl["weight_unit"], pl["dimension_unit"]
    story = [
        Paragraph(pl["seller_name"].upper(), TITLE),
        Paragraph(pl["seller_address"], SMALL),
        Spacer(1, 3 * mm),
        Paragraph("<b>PACKING LIST</b>", STYLES["Heading2"]),
        _grid([
            [Paragraph(f"<b>Messrs / Consignee</b><br/>{pl['buyer_name']}<br/>{pl['buyer_address']}", SMALL),
             Paragraph(f"<b>P/L No.:</b> {pl['packing_list_number']}<br/><b>Date:</b> {pl['packing_list_date']}"
                       f"<br/><b>Invoice No.:</b> {pl['invoice_number']}<br/><b>Your order:</b> {pl['po_number']}", SMALL)],
            [Paragraph(f"<b>Shipper / Exporter:</b> {pl['seller_name']}<br/>"
                       f"<b>Port of loading:</b> {pl['port_of_loading']}", SMALL),
             Paragraph(f"<b>Port of discharge:</b> {pl['port_of_discharge']}", SMALL)],
        ], [140 * mm, 133 * mm], header=False),
        Spacer(1, 3 * mm),
    ]
    rows = [["C/No.", "Item No.", "Description", "Ctns", "Pcs/Ctn", "Qty", "Unit",
             f"N.W. ({wu})", f"G.W. ({wu})", f"Meas. ({du})", "CBM"]]
    for li in pl["line_items"]:
        rows.append([li["carton_numbers"], li["item_code"], Paragraph(li["description"], SMALL), li["cartons"],
                     li["units_per_carton"], li["quantity"], li["unit"], li["net_weight"], li["gross_weight"],
                     li["carton_size"], li["volume"]])
    rows.append(["TOTAL", "", "", pl["total_cartons"], "", pl["total_quantity"], "", pl["total_net_weight"],
                 pl["total_gross_weight"], "", pl["total_volume"]])
    story.append(_grid(rows, [18 * mm, 24 * mm, 82 * mm, 14 * mm, 16 * mm, 14 * mm, 12 * mm, 22 * mm, 22 * mm,
                              26 * mm, 23 * mm]))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(f"<b>{pl['say_total']}</b>", SMALL))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph(f"<b>Shipping marks:</b> {pl['shipping_marks']}", SMALL))
    story.append(Paragraph(pl["notes"], SMALL))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("(Sample document for TrueMargin; fictional companies.)", SMALL))
    doc.build(story)
    return path


def quotation(quote_file: str, out: Path) -> Path:
    """A factory's price quotation for the next order. New codes, new variants, a gift set."""
    q = json.loads((EXAMPLE / quote_file).read_text())
    path = out / q["file"]
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm, invariant=1,
                            title=f"Quotation {q['quote_number']}", author=q["seller_name"])
    story = [
        Paragraph(q["seller_name"].upper(), TITLE),
        Paragraph(q["seller_address"], SMALL),
        Spacer(1, 4 * mm),
        Paragraph("<b>PRICE QUOTATION</b>", STYLES["Heading2"]),
        _grid([
            ["To", "Quotation No.", "Date", "Valid until"],
            [q["buyer_name"], q["quote_number"], q["quote_date"], q["valid_until"]],
        ], [60 * mm, 42 * mm, 38 * mm, 42 * mm]),
        Spacer(1, 4 * mm),
    ]
    rows = [["#", "Item No.", "Description", "Qty", "Unit", f"Unit price ({q['currency']})", "Amount"]]
    total = 0
    for ln in q["lines"]:
        amount = Decimal(ln["unit_price"]) * ln["quantity"]
        total += amount
        rows.append([str(ln["line_no"]), ln["item_code"], Paragraph(ln["description"], SMALL),
                     f"{ln['quantity']:,}", ln["unit"], ln["unit_price"], f"{amount:,.2f}"])
    rows.append(["", "", "", "", "", "TOTAL", f"{total:,.2f}"])
    story.append(_grid(rows, [8 * mm, 30 * mm, 66 * mm, 14 * mm, 14 * mm, 26 * mm, 24 * mm]))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(f"<b>Terms:</b> {q['incoterm']} {q['named_place']}. {q['terms']}", SMALL))
    story.append(Paragraph(q["notes"], SMALL))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("(Sample document for TrueMargin; fictional companies.)", SMALL))
    doc.build(story)
    return path


DOCUMENTS = [
    ("PO-1042 purchase order", lambda out: purchase_order("po_1042.json", out)),
    ("PO-1043 purchase order", lambda out: purchase_order("po_1043.json", out)),
    ("Foshan commercial invoice (USD)", lambda out: commercial_invoice("ci_fsly_260918.json", out)),
    ("Dongguan commercial invoice (CNY)", lambda out: commercial_invoice("ci_dgbw_bw261107.json", out)),
    ("Foshan packing list", lambda out: packing_list("pl_fsly_260918.json", out)),
    ("Dongguan packing list", lambda out: packing_list("pl_dgbw_bw261107.json", out)),
    ("Foshan quotation for the reorder", lambda out: quotation("quote_fsly_q261120.json", out)),
    ("Foshan revised invoice (EXW, new price, extra tables)", lambda out: commercial_invoice("ci_fsly_260918_r1.json", out)),
    ("Foshan invoice copy with new bank details", lambda out: commercial_invoice("ci_fsly_260918_b.json", out)),
]


def main(out_dir: str) -> list[Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    made = [make(out) for _, make in DOCUMENTS]
    for p in made:
        print(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p)
    return made


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "docs" / "examples" / "shipment-1042"))
