"""The rule engine: failed checks become exceptions a named person owns.

Days 2 to 4 wrote checks: each document, each pair of documents, each line matched to a SKU says
what is wrong with it. A check is a fact about a document. An exception is work: it has a type,
an owner, an amount at stake, and it stays open until someone decides it. This module turns the
first into the second, and nothing else. It never decides an exception.

The types below are the discrepancies that cost importers money:

| Type | What happened | Why it costs money |
|---|---|---|
| price_vs_po | a unit price or the total differs from the PO | you pay a price nobody agreed |
| quantity_vs_po | more billed than ordered, or an item that was never ordered | you pay for goods you did not want |
| incoterm_changed | the trade term differs from the PO (FOB became EXW) | freight, insurance and risk move to you |
| hs_code_missing | a line has no usable HS code | the broker guesses, duty cannot be estimated |
| payment_terms_changed | the invoice asks to be paid sooner than the PO allows | you pay before there is proof of shipment |
| bank_details_changed | the bank on the invoice is not the bank on file | the classic invoice fraud |

Two hard rules live in code, not in any agent and not in a policy that can be edited:

* bank_details_changed always goes to the controller, blocks payment, and is never cleared by a
  later document: only a person who has called the supplier back on a known number closes it.
  The database refuses any other owner (V025, exception_bank_change_owner).
* instruction_in_document (text addressed to an automated reader) is treated the same way:
  someone tried to talk to the machine, so a person must look.

Pure functions. The repository (db/flags_repo.py) stores what these return.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from truemargin.exceptions import taxonomy

STAGE = "documents"
RAISED_BY = "rules"

CONTROLLER, AP_CLERK, OPS = "controller", "ap_clerk", "ops"


@dataclass(frozen=True)
class FlagType:
    code: str
    title: str
    owner_role: str
    blocks_payment: bool = False
    hard_rule: bool = False          # never cleared by a later document, never routed elsewhere


TYPES: dict[str, FlagType] = {t.code: t for t in (
    FlagType("price_vs_po", "Price differs from the PO", AP_CLERK, blocks_payment=True),
    FlagType("quantity_vs_po", "Quantity billed differs from the PO", AP_CLERK, blocks_payment=True),
    FlagType("incoterm_changed", "Incoterm changed from the PO", OPS, blocks_payment=True),
    FlagType("hs_code_missing", "HS code missing on a line", OPS),
    FlagType("payment_terms_changed", "Payment terms changed from the PO", AP_CLERK, blocks_payment=True),
    FlagType("bank_details_changed", "Bank details differ from the supplier file", CONTROLLER,
             blocks_payment=True, hard_rule=True),
    FlagType("instruction_in_document", "Document contains instructions to an automated reader", CONTROLLER,
             blocks_payment=True, hard_rule=True),
    FlagType("supplier_mismatch", "Invoice is not from the PO's supplier", CONTROLLER, blocks_payment=True),
    FlagType("duplicate_invoice", "Invoice number already on file", AP_CLERK, blocks_payment=True),
    FlagType("unknown_po", "Invoice quotes no PO we issued", AP_CLERK, blocks_payment=True),
    FlagType("invoice_arithmetic", "Invoice does not add up", AP_CLERK, blocks_payment=True),
    FlagType("unreadable_document", "Part of the document could not be read reliably", AP_CLERK),
    FlagType("packing_vs_invoice", "Packing list and invoice disagree", OPS, blocks_payment=True),
    FlagType("packing_list_arithmetic", "Packing list does not add up", OPS),
    FlagType("booking_differs", "Packed cargo differs from the booking", OPS),
    FlagType("sku_unconfirmed", "Supplier item not yet mapped to a SKU", OPS),
    FlagType("document_check", "Document check failed", AP_CLERK),
)}

# One owner list for the whole build: day 21's taxonomy decides who owns each type (the buyer for
# what the factory has to fix, the AP clerk for invoices that don't add up or repeat, ops for cargo).
# Kamran's call on 18 Dec 2026, after day 5 and day 21 had routed price and quantity differently.
# The hard rules keep the controller whatever the taxonomy says.
TYPES = {code: t if t.hard_rule else replace(t, owner_role=taxonomy.get(code).owner) for code, t in TYPES.items()}

CHECK_TO_TYPE: dict[str, str] = {
    # day 2: the invoice against the PO and the supplier file
    "price_differs": "price_vs_po", "total_differs": "price_vs_po", "currency_differs": "price_vs_po",
    "over_shipped": "quantity_vs_po", "item_not_on_po": "quantity_vs_po",
    "incoterm_differs": "incoterm_changed",
    "bank_details_changed": "bank_details_changed",
    "seller_not_po_supplier": "supplier_mismatch",
    "duplicate_invoice_number": "duplicate_invoice",
    "po_not_found": "unknown_po", "no_po_number": "unknown_po",
    "line_arithmetic": "invoice_arithmetic", "total_arithmetic": "invoice_arithmetic",
    "deposit_balance": "invoice_arithmetic",
    "low_confidence": "unreadable_document", "missing_field": "unreadable_document",
    "unreadable_amount": "unreadable_document", "unreadable_quantity": "unreadable_document",
    "unreadable_value": "unreadable_document", "unknown_currency": "unreadable_document",
    "no_lines": "unreadable_document", "no_blueprint_match": "unreadable_document",
    "unknown_unit": "unreadable_document",
    # day 5
    "hs_code_missing": "hs_code_missing",
    "payment_terms_differs": "payment_terms_changed",
    "instruction_in_document": "instruction_in_document",
    # day 3: invoice against packing list, packing list arithmetic, the load against the booking
    "invoiced_vs_packed": "packing_vs_invoice", "not_packed": "packing_vs_invoice",
    "packed_not_invoiced": "packing_vs_invoice", "pl_invoice_differs": "packing_vs_invoice",
    "pl_po_differs": "packing_vs_invoice", "pl_seller_differs": "packing_vs_invoice",
    "unit_differs": "packing_vs_invoice",
    "carton_math": "packing_list_arithmetic", "carton_numbers_overlap": "packing_list_arithmetic",
    "total_cartons": "packing_list_arithmetic", "total_quantity": "packing_list_arithmetic",
    "total_gross_weight": "packing_list_arithmetic", "total_net_weight": "packing_list_arithmetic",
    "total_volume": "packing_list_arithmetic", "description_changed": "packing_list_arithmetic",
    "booked_packages_differ": "booking_differs", "booked_weight_differs": "booking_differs",
    "booked_volume_differs": "booking_differs", "over_container_volume": "booking_differs",
    "over_max_payload": "booking_differs",
}

# Warnings normally stay on the document. These still need someone to act: the forwarder files
# the bill of lading and the VGM from the booking, so the booking must be corrected first.
RAISE_WARNINGS = {"booked_packages_differ", "booked_weight_differs", "booked_volume_differs"}


@dataclass(frozen=True)
class CheckRow:
    code: str
    severity: str
    message: str
    path: str | None = None


@dataclass(frozen=True)
class Line:
    item_code: str
    quantity: int
    unit_price_minor: int


@dataclass(frozen=True)
class PoLine:
    item_code: str
    quantity: int
    unit_price_minor: int


@dataclass(frozen=True)
class DocumentContext:
    """What the rule engine needs to know about one stored document."""
    document_id: int
    invoice_number: str | None = None
    supplier_code: str | None = None
    po_number: str | None = None
    shipment_ref: str | None = None
    currency: str | None = None
    total_minor: int | None = None
    balance_minor: int | None = None
    lines: tuple[Line, ...] = ()
    po_lines: tuple[PoLine, ...] = ()


@dataclass(frozen=True)
class Flag:
    exception_key: str
    type: str
    owner_role: str
    title: str
    supplier_code: str | None
    po_number: str | None
    shipment_ref: str | None
    document_id: int | None
    amount_minor: int | None
    currency: str | None
    evidence: dict = field(default_factory=dict)

    @property
    def spec(self) -> FlagType:
        return TYPES[self.type]

    def row(self) -> dict:
        return {"key": self.exception_key, "type": self.type, "stage": STAGE, "owner": self.owner_role,
                "title": self.title, "supplier": self.supplier_code, "po": self.po_number,
                "shipment": self.shipment_ref, "doc": self.document_id, "amount": self.amount_minor,
                "currency": self.currency, "evidence": self.evidence, "raised_by": RAISED_BY}

    def event_detail(self) -> dict:
        """What goes on the bus. Never bank values, never document text: ids and the type only."""
        return {"exceptionKey": self.exception_key, "type": self.type, "ownerRole": self.owner_role,
                "title": self.title, "documentId": self.document_id, "poNumber": self.po_number,
                "supplierCode": self.supplier_code, "shipmentRef": self.shipment_ref,
                "amountMinor": self.amount_minor, "currency": self.currency,
                "blocksPayment": self.spec.blocks_payment, "hardRule": self.spec.hard_rule}


class RoutingError(ValueError):
    pass


def owner_for(type_code: str) -> str:
    """Who decides. For the hard rules this is not configurable, and saying otherwise is an error."""
    t = TYPES.get(type_code, TYPES["document_check"])
    if t.code == "bank_details_changed" and t.owner_role != CONTROLLER:     # pragma: no cover - guard
        raise RoutingError("bank detail changes go to the controller")
    return t.owner_role


def type_for(check: CheckRow) -> str | None:
    """The exception type a failed check raises, or None if it stays a note on the document."""
    if check.severity != "error" and check.code not in RAISE_WARNINGS:
        return None
    return CHECK_TO_TYPE.get(check.code, "document_check")


def _money_at_risk(ctx: DocumentContext) -> int | None:
    return ctx.balance_minor if ctx.balance_minor is not None else ctx.total_minor


def amount_for(type_code: str, ctx: DocumentContext) -> int | None:
    """The amount at stake, in the invoice currency's minor units, from code (never from a model).

    price: what the invoice charges above (or below) PO prices for the quantities billed;
    quantity: the PO value of units billed beyond the PO, plus lines that were never ordered;
    payment terms, bank, instructions, duplicates: the money that would leave if it were paid.
    """
    po = {p.item_code: p for p in ctx.po_lines}
    if type_code == "price_vs_po":
        diffs = [(ln.unit_price_minor - po[ln.item_code].unit_price_minor) * ln.quantity
                 for ln in ctx.lines if ln.item_code in po]
        return sum(diffs) if diffs else None
    if type_code == "quantity_vs_po":
        extra = 0
        for ln in ctx.lines:
            p = po.get(ln.item_code)
            extra += max(ln.quantity - p.quantity, 0) * p.unit_price_minor if p else ln.quantity * ln.unit_price_minor
        return extra if ctx.lines else None
    if type_code in ("payment_terms_changed", "bank_details_changed", "instruction_in_document",
                     "duplicate_invoice", "supplier_mismatch", "incoterm_changed"):
        return _money_at_risk(ctx)
    return None


def _group(checks: list[CheckRow]) -> dict[str, list[CheckRow]]:
    out: dict[str, list[CheckRow]] = {}
    for c in checks:
        t = type_for(c)
        if t:
            out.setdefault(t, []).append(c)
    return out


def _evidence(checks: list[CheckRow], **extra) -> dict:
    return {"checks": [{"code": c.code, "severity": c.severity, "message": c.message, "path": c.path}
                       for c in checks], **{k: v for k, v in extra.items() if v is not None}}


def for_document(ctx: DocumentContext, checks: list[CheckRow]) -> list[Flag]:
    """One exception per type per document, with every failed check of that type as evidence."""
    flags = []
    for type_code, group in sorted(_group(checks).items()):
        t = TYPES[type_code]
        flags.append(Flag(
            exception_key=f"doc:{ctx.document_id}:{type_code}", type=type_code, owner_role=owner_for(type_code),
            title=f"{t.title}: {ctx.invoice_number or f'document {ctx.document_id}'}",
            supplier_code=ctx.supplier_code, po_number=ctx.po_number, shipment_ref=ctx.shipment_ref,
            document_id=ctx.document_id, amount_minor=amount_for(type_code, ctx), currency=ctx.currency,
            evidence=_evidence(group, invoiceNumber=ctx.invoice_number,
                               blocksPayment=t.blocks_payment, hardRule=t.hard_rule)))
    return flags


def for_scope(scope: str, ref: str, checks: list[CheckRow], *, supplier_code: str | None = None,
              po_number: str | None = None, shipment_ref: str | None = None,
              document_id: int | None = None) -> list[Flag]:
    """Cross-document checks (day 3): one exception per type per PO or shipment."""
    flags = []
    for type_code, group in sorted(_group(checks).items()):
        t = TYPES[type_code]
        flags.append(Flag(
            exception_key=f"{scope}:{ref}:{type_code}", type=type_code, owner_role=owner_for(type_code),
            title=f"{t.title}: {ref}", supplier_code=supplier_code, po_number=po_number, shipment_ref=shipment_ref,
            document_id=document_id, amount_minor=None, currency=None,
            evidence=_evidence(group, scope=scope, ref=ref, blocksPayment=t.blocks_payment)))
    return flags


def for_unmatched_items(ctx: DocumentContext, lines: list[dict]) -> list[Flag]:
    """Day 4: invoice or packing list lines whose supplier code has no confirmed SKU yet."""
    waiting = [ln for ln in lines if ln["status"] in ("suggested", "unknown")]
    if not waiting:
        return []
    t = TYPES["sku_unconfirmed"]
    return [Flag(
        exception_key=f"doc:{ctx.document_id}:sku_unconfirmed", type=t.code, owner_role=owner_for(t.code),
        title=f"{t.title}: {ctx.invoice_number or f'document {ctx.document_id}'}",
        supplier_code=ctx.supplier_code, po_number=ctx.po_number, shipment_ref=ctx.shipment_ref,
        document_id=ctx.document_id, amount_minor=None, currency=None,
        evidence={"lines": [{"lineNo": ln["line_no"], "status": ln["status"], "description": ln["description"]}
                            for ln in waiting]})]


def may_clear(type_code: str) -> bool:
    """A later document that no longer fails a check clears its exception, except for hard rules."""
    return not TYPES.get(type_code, TYPES["document_check"]).hard_rule
