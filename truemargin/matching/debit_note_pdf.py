"""The debit note as a one-page A4 PDF.

Two versions of the same note: the draft a person reviews ("DRAFT: for approval", both
settlements proposed), and the issued note after the decision, which states the one that
was chosen. Both are deterministic: same note, same bytes, same SHA-256.
"""
from __future__ import annotations

from truemargin import pdf
from truemargin.matching.debit_note import DebitNote, Settlement, amount_in_words

LEFT, RIGHT, TOP = 45.0, 550.0, 800.0


def _row(page: pdf.Page, y: float, cells: list[tuple[str, float, str]], bold: bool = False, size: float = 8) -> None:
    for text, x, align in cells:
        page.text(x, y, text, size, bold, align)


def render(note: DebitNote, *, issued: bool = False, settlement: Settlement | None = None,
           applied_to: str | None = None) -> bytes:
    """`issued` False: the draft for approval. True: the note as decided, naming its settlement."""
    if issued and settlement is None:
        raise ValueError("an issued debit note states how it is settled")
    doc = pdf.Document(f"Debit note {note.number}", note.buyer.name)
    p = doc.page()

    # Who it is from, and what it is.
    p.text(LEFT, TOP, note.buyer.name, 16, bold=True)
    p.text(LEFT, TOP - 14, note.buyer.address, 8.5)
    p.text(RIGHT, TOP, "DEBIT NOTE", 18, bold=True, align="right")
    p.text(RIGHT, TOP - 16, note.number, 11, bold=True, align="right")
    p.text(RIGHT, TOP - 29, f"Date: {note.issue_date.isoformat()}", 9, align="right")
    y = TOP - 48
    if not issued:
        p.box(LEFT, y - 6, RIGHT - LEFT, 18, fill_gray=0.92, stroke_gray=0.55)
        p.text(LEFT + 6, y, "DRAFT FOR APPROVAL. Not valid until Oakline Home Co. confirms the settlement.", 9,
               bold=True)
        y -= 26
    else:
        y -= 8

    # To, and the documents it rests on.
    p.text(LEFT, y, "To", 8, bold=True)
    p.text(LEFT, y - 12, note.supplier.name, 9.5, bold=True)
    p.paragraph(LEFT, y - 24, note.supplier.address, 240, 8.5)
    refs = [("Purchase order", note.po_number),
            ("Terms", f"{note.incoterm} {note.named_place}, Incoterms 2020"),
            ("Commercial invoice", note.invoice_number + (f" of {note.invoice_date.isoformat()}"
                                                          if note.invoice_date else "")),
            ("Packing list", note.packing_list_number or "none received"),
            ("Shipment", note.shipment_ref or "-"),
            ("Received", f"{note.received_on.isoformat()}, {note.warehouse}")]
    ry = y
    for label, value in refs:
        p.text(305, ry, label, 8, bold=True)
        p.text(390, ry, value, 8)
        ry -= 12
    y = min(ry, y - 50) - 14

    # The line.
    ln = note.line
    cols = [("Item", LEFT + 4, "left"), ("Description", 108, "left"), ("Invoiced", 302, "right"),
            ("Packed", 357, "right"), ("Received", 405, "right"), ("Short", 440, "right"),
            ("Unit price", 492, "right"), ("Amount", RIGHT - 4, "right")]
    p.box(LEFT, y - 5, RIGHT - LEFT, 16, fill_gray=0.9, stroke_gray=None)
    _row(p, y, cols, bold=True)
    y -= 18
    desc = pdf.wrap(ln.description, 160, 8)
    packed = "-" if ln.packed is None else str(ln.packed)
    _row(p, y, [(ln.item_code, LEFT + 4, "left"), (desc[0], 108, "left"), (str(ln.invoiced), 302, "right"),
                (packed, 357, "right"), (str(ln.received), 405, "right"), (str(ln.short), 440, "right"),
                (_amount(ln.unit_price), 492, "right"),
                (_amount(ln.amount), RIGHT - 4, "right")])
    for extra in desc[1:]:
        y -= 11
        p.text(108, y, extra, 8)
    if ln.cartons is not None and ln.units_per_carton is not None:
        y -= 11
        p.text(108, y, f"Packed as {ln.cartons} cartons x {ln.units_per_carton} pcs"
               + (f", cartons {note.carton_numbers}" if note.carton_numbers else ""), 7.5)
    y -= 8
    p.line(LEFT, y, RIGHT, y)
    y -= 16
    p.text(400, y, "Total debit", 9.5, bold=True)
    p.text(RIGHT - 4, y, f"{note.total.currency} {_amount(note.total)}", 9.5, bold=True, align="right")
    y -= 14
    p.text(LEFT, y, amount_in_words(note.total), 8, bold=True)
    y -= 22

    # Why, and how it is settled.
    p.text(LEFT, y, "Reason", 9, bold=True)
    y = p.paragraph(LEFT, y - 13, note.reason, RIGHT - LEFT, 8.5) - 8
    p.text(LEFT, y, "Settlement", 9, bold=True)
    amount = f"{note.total.currency} {_amount(note.total)}"
    if not issued:
        text = (f"Proposed: we deduct {amount} from the balance payment of your next order with us, or you refund "
                f"{amount} by T/T. Oakline Home Co. will confirm which in the issued note.")
    elif settlement is Settlement.CREDIT_NEXT_PO:
        target = f"purchase order {applied_to}" if applied_to else "your next purchase order with us"
        text = (f"We deduct {amount} from the balance payment of {target}. Please show the deduction on your "
                f"commercial invoice for that order.")
    else:
        text = (f"Please refund {amount} by T/T within 30 days of this note and send us the bank slip. Bank "
                f"charges on your side are yours.")
    y = p.paragraph(LEFT, y - 13, text, RIGHT - LEFT, 8.5) - 8
    p.paragraph(LEFT, y, "Please confirm receipt of this debit note by return.", RIGHT - LEFT, 8.5)

    p.line(LEFT, 60, RIGHT, 60, 0.4)
    p.text(LEFT, 48, f"{note.buyer.name} - accounts payable - {note.number}", 7.5)
    p.text(RIGHT, 48, "Issued" if issued else "Draft", 7.5, align="right")
    return doc.to_bytes()


def _amount(m) -> str:
    whole, cents = divmod(m.minor, 100)
    return f"{whole:,}.{cents:02d}"
