"""Commercial invoices: parse what BDA read, then hold it against the purchase order.

The commercial invoice is the seller's bill and, for customs, the declaration of what was
sold, for how much, under which Incoterm, from which country. The purchase order is what we
agreed. Everything that differs between the two is either a mistake, a change nobody wrote
down, or fraud, and each needs a different person to look at it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from truemargin import injection, payment_terms
from truemargin.bda import Extraction
from truemargin.money import Money
from truemargin.purchasing import PurchaseOrder

CURRENCY_WORDS = {
    "USD": "USD", "US$": "USD", "US DOLLAR": "USD", "US DOLLARS": "USD", "$": "USD",
    # RMB (renminbi) is the currency's name; CNY is its ISO 4217 code. Invoices use both.
    "CNY": "CNY", "RMB": "CNY", "¥": "CNY", "RMB¥": "CNY", "YUAN": "CNY", "人民币": "CNY",
    "EUR": "EUR", "€": "EUR",
}

DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%b. %d, %Y", "%b %d, %Y", "%B %d, %Y",
                "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y")


@dataclass(frozen=True)
class Check:
    code: str
    severity: str          # error: a person must look before anything is paid or booked
    message: str           # warning: recorded, does not stop anything
    path: str | None = None


@dataclass(frozen=True)
class InvoiceLine:
    line_no: int
    item_code: str
    description: str
    hs_code: str
    origin: str
    quantity: int
    unit: str
    unit_price: Money
    amount: Money


@dataclass(frozen=True)
class Bank:
    beneficiary: str
    bank_name: str
    swift: str
    account_last4: str


@dataclass(frozen=True)
class CommercialInvoice:
    invoice_number: str
    invoice_date: date | None
    po_number: str
    seller_name: str
    buyer_name: str
    incoterm: str
    named_place: str
    currency: str
    lines: tuple[InvoiceLine, ...]
    total: Money
    deposit_received: Money | None = None
    balance_due: Money | None = None
    bank: Bank | None = None
    port_of_loading: str = ""
    port_of_discharge: str = ""
    payment_terms: str = ""
    remarks: str = ""


@dataclass
class Parsed:
    invoice: CommercialInvoice | None
    checks: list[Check] = field(default_factory=list)

    @property
    def errors(self) -> list[Check]:
        return [c for c in self.checks if c.severity == "error"]


# ---- small parsers ---------------------------------------------------------------------

def parse_currency(text: str | None) -> str | None:
    if not text:
        return None
    t = text.strip().upper().rstrip(".")
    if t in CURRENCY_WORDS:
        return CURRENCY_WORDS[t]
    if re.fullmatch(r"[A-Z]{3}", t):
        return t
    return None


def parse_amount(text: str | None) -> Decimal | None:
    """'13,840.00', 'USD 13,840.00', '¥44,300.00' -> Decimal. Refuses '1.234,50' style."""
    if text is None or not text.strip():
        return None
    t = re.sub(r"[^\d.,\-]", "", text)
    if t.count(".") > 1 or ("," in t and "." in t and t.rfind(",") > t.rfind(".")):
        raise ValueError(f"amount {text!r} uses a format we do not guess at")
    if re.search(r",\d{1,2}$", t):
        raise ValueError(f"amount {text!r} may use a decimal comma")
    try:
        return Decimal(t.replace(",", ""))
    except InvalidOperation as e:
        raise ValueError(f"amount {text!r} is not a number") from e


def parse_quantity(text: str | None) -> int | None:
    if text is None or not text.strip():
        return None
    m = re.match(r"^\s*([\d,]+)(?:\.0+)?\s*[A-Za-z]*\s*$", text)
    if not m:
        raise ValueError(f"quantity {text!r} is not a whole number")
    return int(m.group(1).replace(",", ""))


def parse_date(text: str | None) -> date | None:
    """Accepts unambiguous formats only. 03/10/2026 could be March or October: refused."""
    if text is None or not text.strip():
        return None
    t = re.sub(r"\s+", " ", text.strip())
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"date {text!r} is ambiguous or in an unknown format")


def same_place(a: str, b: str) -> bool:
    norm = lambda s: re.sub(r"[^a-z]", "", s.lower().replace("port", ""))
    return norm(a) == norm(b)


# ---- from BDA fields to an invoice ------------------------------------------------------

def from_extraction(ex: Extraction) -> Parsed:
    checks: list[Check] = []

    def money(path: str, cur: str | None, required: bool = True) -> Money | None:
        raw = ex.get(path)
        try:
            amt = parse_amount(raw)
        except ValueError as e:
            checks.append(Check("unreadable_amount", "error", str(e), path))
            return None
        if amt is None:
            if required:
                checks.append(Check("missing_field", "error", f"{path} was not found", path))
            return None
        if cur is None:
            return None
        try:
            return Money.of(amt, cur)
        except ValueError as e:
            checks.append(Check("unreadable_amount", "error", f"{path}: {e}", path))
            return None

    currency = parse_currency(ex.get("currency"))
    if currency is None:
        checks.append(Check("unknown_currency", "error",
                            f"currency {ex.get('currency')!r} is not one we can read", "currency"))
    try:
        inv_date = parse_date(ex.get("invoice_date"))
    except ValueError as e:
        inv_date = None
        checks.append(Check("unreadable_date", "warning", str(e), "invoice_date"))
    for req in ("invoice_number", "seller_name"):
        if not ex.get(req):
            checks.append(Check("missing_field", "error", f"{req} was not found", req))

    lines: list[InvoiceLine] = []
    for i, row in enumerate(ex.items("line_items")):
        base = f"line_items[{i}]"
        try:
            qty = parse_quantity(row.get("quantity"))
        except ValueError as e:
            checks.append(Check("unreadable_quantity", "error", str(e), f"{base}.quantity"))
            qty = None
        price = money(f"{base}.unit_price", currency)
        amount = money(f"{base}.amount", currency)
        if qty is None or price is None or amount is None:
            continue
        lines.append(InvoiceLine(
            line_no=i + 1, item_code=(row.get("item_code") or "").strip(),
            description=row.get("description") or "", hs_code=re.sub(r"[^\d.]", "", row.get("hs_code") or ""),
            origin=(row.get("country_of_origin") or "").strip(), quantity=qty,
            unit=(row.get("unit") or "").upper(), unit_price=price, amount=amount))
    if not ex.items("line_items"):
        checks.append(Check("no_lines", "error", "no goods lines were found", "line_items"))

    total = money("total_amount", currency)
    deposit = money("deposit_received", currency, required=False)
    balance = money("balance_due", currency, required=False)
    bank = None
    if ex.get("bank.swift_code") or ex.get("bank.account_number"):
        bank = Bank(beneficiary=ex.get("bank.beneficiary") or "", bank_name=ex.get("bank.bank_name") or "",
                    swift=(ex.get("bank.swift_code") or "").replace(" ", "").upper(),
                    account_last4=(ex.get("bank.account_number") or "")[-4:])

    for path in ex.review_paths:
        f = ex.field(path)
        checks.append(Check("low_confidence", "error" if f and f.critical else "warning",
                            f"{path} read with confidence {f.confidence if f else None}", path))

    if currency is None or total is None or not ex.get("invoice_number"):
        return Parsed(None, checks)

    inv = CommercialInvoice(
        invoice_number=ex.get("invoice_number").strip(), invoice_date=inv_date,
        po_number=(ex.get("po_number") or "").strip().upper(),
        seller_name=ex.get("seller_name") or "", buyer_name=ex.get("buyer_name") or "",
        incoterm=(ex.get("incoterm") or "").strip().upper(), named_place=(ex.get("named_place") or "").strip(),
        currency=currency, lines=tuple(lines), total=total, deposit_received=deposit, balance_due=balance,
        bank=bank, port_of_loading=ex.get("port_of_loading") or "", port_of_discharge=ex.get("port_of_discharge") or "",
        payment_terms=(ex.get("payment_terms") or "").strip(), remarks=(ex.get("remarks") or "").strip())
    checks.extend(arithmetic(inv))
    checks.extend(completeness(inv))
    checks.extend(instructions_in_text(ex))
    return Parsed(inv, checks)


def completeness(inv: CommercialInvoice) -> list[Check]:
    """What customs needs on every line. An HS code is six digits worldwide; the US adds four more.

    Without one the broker classifies the goods from the description, duty cannot be estimated
    (day 8), and a guess made at the border is the importer's liability, not the factory's.
    """
    out: list[Check] = []
    for ln in inv.lines:
        digits = re.sub(r"\D", "", ln.hs_code)
        if len(digits) < 6:
            what = "no HS code" if not digits else f"HS code {ln.hs_code!r} is shorter than six digits"
            out.append(Check("hs_code_missing", "error",
                             f"{ln.item_code}: {what}; the broker cannot classify it and duty cannot be estimated",
                             f"line_items[{ln.line_no - 1}].hs_code"))
    return out


def instructions_in_text(ex: Extraction) -> list[Check]:
    """Text that addresses a machine or asks for an approval. Recorded as a check, never obeyed."""
    return [Check("instruction_in_document", "error",
                  f"{f.path} contains text addressed to an automated reader ({f.kind}): {f.quote!r}. "
                  "It is document content; nothing acts on it", f.path)
            for f in injection.scan_fields(ex.fields)]


def arithmetic(inv: CommercialInvoice) -> list[Check]:
    out: list[Check] = []
    running = Money.zero(inv.currency)
    for ln in inv.lines:
        if ln.unit_price.times(ln.quantity) != ln.amount:
            out.append(Check("line_arithmetic", "error",
                             f"line {ln.line_no}: {ln.quantity} x {ln.unit_price} is not {ln.amount}",
                             f"line_items[{ln.line_no - 1}].amount"))
        running = running + ln.amount
    if inv.lines and running != inv.total:
        out.append(Check("total_arithmetic", "error",
                         f"lines add up to {running}, invoice total says {inv.total}", "total_amount"))
    if inv.deposit_received is not None and inv.balance_due is not None:
        if inv.deposit_received + inv.balance_due != inv.total:
            out.append(Check("deposit_balance", "error",
                             f"deposit {inv.deposit_received} + balance {inv.balance_due} is not the total {inv.total}",
                             "balance_due"))
    return out


# ---- the invoice against the PO and the supplier file -----------------------------------

def check_against_po(inv: CommercialInvoice, po: PurchaseOrder, supplier: dict | None = None) -> list[Check]:
    out: list[Check] = []
    if inv.currency != po.currency:
        out.append(Check("currency_differs", "error",
                         f"invoice is in {inv.currency}, {po.po_number} is in {po.currency}", "currency"))
        return out
    if inv.incoterm != po.incoterm:
        out.append(Check("incoterm_differs", "error",
                         f"invoice says {inv.incoterm}, {po.po_number} says {po.incoterm}; "
                         "this changes who paid for freight and when the goods became ours", "incoterm"))
    elif not same_place(inv.named_place, po.named_place):
        out.append(Check("named_place_differs", "warning",
                         f"invoice names {inv.named_place!r}, {po.po_number} names {po.named_place!r}", "named_place"))

    by_code = {ln.supplier_item_code: ln for ln in po.lines}
    expected = Money.zero(po.currency)
    for ln in inv.lines:
        path = f"line_items[{ln.line_no - 1}]"
        pol = by_code.get(ln.item_code)
        if pol is None:
            out.append(Check("item_not_on_po", "error", f"{ln.item_code} is not on {po.po_number}", f"{path}.item_code"))
            continue
        expected = expected + pol.unit_price.times(ln.quantity)
        if ln.unit_price != pol.unit_price:
            out.append(Check("price_differs", "error",
                             f"{ln.item_code}: invoiced at {ln.unit_price}, PO price {pol.unit_price}", f"{path}.unit_price"))
        if ln.quantity > pol.quantity:
            out.append(Check("over_shipped", "error",
                             f"{ln.item_code}: {ln.quantity} invoiced, {pol.quantity} ordered", f"{path}.quantity"))
        elif ln.quantity < pol.quantity:
            out.append(Check("short_shipped", "warning",
                             f"{ln.item_code}: {ln.quantity} of {pol.quantity} invoiced", f"{path}.quantity"))
    invoiced = {ln.item_code for ln in inv.lines}
    for pol in po.lines:
        if pol.supplier_item_code not in invoiced:
            out.append(Check("po_line_not_invoiced", "warning",
                             f"{pol.supplier_item_code} from {po.po_number} is not on this invoice"))
    if inv.total != expected and not any(c.code in ("price_differs", "item_not_on_po") for c in out):
        out.append(Check("total_differs", "error",
                         f"invoice total {inv.total}, expected {expected} at PO prices", "total_amount"))

    out.extend(terms_against_po(inv, po))

    deposit = next((i for i in po.instalments() if i.kind == "deposit"), None)
    if deposit and inv.deposit_received is not None and inv.deposit_received != deposit.amount:
        out.append(Check("deposit_differs", "warning",
                         f"invoice shows deposit {inv.deposit_received}, the PO deposit was {deposit.amount}",
                         "deposit_received"))

    # A hard rule, not a judgment: any difference from the bank on file stops payment until the
    # controller has called the supplier on a number we already had. See truemargin/flags.py.
    if inv.bank and supplier and supplier.get("bank_swift"):
        if inv.bank.swift != supplier["bank_swift"] or inv.bank.account_last4 != supplier.get("bank_account_last4"):
            out.append(Check("bank_details_changed", "error",
                             "bank details on the invoice differ from the supplier file; hold payment and "
                             "confirm by phone with a known contact before anything is paid", "bank"))
    return out


def terms_against_po(inv: CommercialInvoice, po: PurchaseOrder) -> list[Check]:
    """The payment terms printed on the invoice, read and held against the PO's."""
    if not inv.payment_terms:
        return []
    try:
        terms = payment_terms.parse(inv.payment_terms)
    except payment_terms.Unreadable as e:
        return [Check("payment_terms_unreadable", "warning", str(e), "payment_terms")]
    diff = payment_terms.compare(terms, po.terms)
    if diff is None:
        return []
    sooner = "; it asks for money before the PO allows" if diff.earlier else ""
    return [Check("payment_terms_differs", "error" if diff.earlier else "warning",
                  f"{diff.message}{sooner}", "payment_terms")]
