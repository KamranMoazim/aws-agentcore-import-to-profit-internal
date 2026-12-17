"""Debit notes: what we tell a supplier they owe us back, and who may decide that.

A debit note is the buyer's document: "we debit your account with 110.00 USD, because you
invoiced 100 lamps and shipped 95". It does not move money. What moves money is how it is
settled, and that is a person's decision:

| Settlement | What happens | When it fits |
| --- | --- | --- |
| Credit on the next PO | the amount comes off what we pay on the supplier's next order | an ongoing supplier; the usual way with Chinese factories |
| Refund | the supplier sends the money back by T/T | the last order, or a supplier we are leaving |
| Reject | no claim: we accept the loss | the claim is wrong, or not worth the relationship |

Why factories prefer the credit: a refund is an outbound foreign-currency payment, which a
Chinese exporter has to justify to its bank under SAFE's foreign exchange rules, with
paperwork for a payment that has no export behind it. A credit is a lower price on the next
export invoice, which is ordinary. It also keeps the buyer coming back. For the buyer, the
credit is only as good as the next order: a credit with a supplier you stop using is a
loss you haven't written off yet.

The system drafts the note. A person decides. The identity that drafted cannot decide, and
a note is decided once.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from enum import Enum

from truemargin.money import Money


class NotAllowed(ValueError):
    """The caller may not make this decision (separation of duties, or it is already made)."""


class Invalid(ValueError):
    pass


class Settlement(str, Enum):
    CREDIT_NEXT_PO = "credit_next_po"
    REFUND = "refund"


class Decision(str, Enum):
    APPROVE_CREDIT = "approve_credit"
    APPROVE_REFUND = "approve_refund"
    REJECT = "reject"

    @property
    def settlement(self) -> Settlement | None:
        return {Decision.APPROVE_CREDIT: Settlement.CREDIT_NEXT_PO,
                Decision.APPROVE_REFUND: Settlement.REFUND}.get(self)


# draft -> pending_decision (waiting for a person, with a task token) -> approved | rejected;
# approved -> applied (the credit is on a PO, or the refund came in).
STATUSES = ("draft", "pending_decision", "approved", "rejected", "applied")
TRANSITIONS = {
    "draft": {"pending_decision"},
    "pending_decision": {"pending_decision", "approved", "rejected"},     # a new token after an escalation
    "approved": {"applied"},
    "rejected": set(),
    "applied": set(),
}

NUMBER = re.compile(r"^DN-(\d{4})-(\d{4})$")
MIN_REASON = 10
SYSTEM = "system:debit-note-workflow"
# A person: an IAM user, or a role session (SSO, assumed role). Not a service, not "unknown".
PERSON_ARN = re.compile(r"^arn:aws:(iam::\d{12}:user/.+|sts::\d{12}:assumed-role/([^/]+)/.+)$")


def number(year: int, seq: int) -> str:
    """DN-2026-0001. Numbered per calendar year of issue, without gaps (the counter is in the database)."""
    if not 2000 <= year <= 9999 or not 1 <= seq <= 9999:
        raise Invalid(f"no debit note number for year {year}, sequence {seq}")
    return f"DN-{year:04d}-{seq:04d}"


def parse_number(s: str) -> tuple[int, int]:
    m = NUMBER.match((s or "").strip().upper())
    if not m:
        raise Invalid(f"{s!r} is not a debit note number (DN-YYYY-NNNN)")
    return int(m.group(1)), int(m.group(2))


def check_transition(old: str, new: str) -> None:
    if new not in TRANSITIONS.get(old, set()):
        raise NotAllowed(f"a {old} debit note cannot become {new}")


def check_decider(decider: str, drafted_by: str, system_roles: frozenset[str] | set[str] = frozenset()) -> str:
    """The decider must be a person, and not the identity that drafted the note.

    `system_roles` are the IAM role names our own Lambdas run as: a session of one of them is
    the system, however it got there.
    """
    decider = (decider or "").strip()
    m = PERSON_ARN.match(decider)
    if not m:
        raise NotAllowed(f"{decider or 'an unknown caller'} is not a person's IAM identity")
    if decider == drafted_by:
        raise NotAllowed("the identity that drafted a debit note cannot decide it")
    role = m.group(2)
    if role and role in system_roles:
        raise NotAllowed(f"{role} is the system's own role: the system drafts, a person decides")
    return decider


def check_reason(decision: Decision, reason: str | None) -> str:
    reason = (reason or "").strip()
    if decision is Decision.REJECT and len(reason) < MIN_REASON:
        raise Invalid(f"a rejection needs a reason of at least {MIN_REASON} characters")
    return reason


@dataclass(frozen=True)
class Party:
    name: str
    address: str


@dataclass(frozen=True)
class NoteLine:
    item_code: str
    description: str
    sku: str
    invoiced: int
    packed: int | None
    cartons: int | None
    units_per_carton: int | None
    received: int
    short: int                  # the units claimed: billed and never packed
    unit_price: Money

    @property
    def amount(self) -> Money:
        return self.unit_price.times(self.short)


@dataclass(frozen=True)
class DebitNote:
    number: str
    issue_date: date
    supplier_code: str
    supplier: Party
    buyer: Party
    po_number: str
    invoice_number: str
    invoice_date: date | None
    packing_list_number: str | None
    carton_numbers: str | None
    shipment_ref: str | None
    received_on: date
    warehouse: str
    incoterm: str
    named_place: str
    line: NoteLine
    reason: str

    @property
    def total(self) -> Money:
        return self.line.amount


_ONES = ["", "ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE", "TEN", "ELEVEN", "TWELVE",
         "THIRTEEN", "FOURTEEN", "FIFTEEN", "SIXTEEN", "SEVENTEEN", "EIGHTEEN", "NINETEEN"]
_TENS = ["", "", "TWENTY", "THIRTY", "FORTY", "FIFTY", "SIXTY", "SEVENTY", "EIGHTY", "NINETY"]
_CURRENCY_WORDS = {"USD": ("US DOLLARS", "CENTS"), "CNY": ("CHINESE YUAN", "FEN"), "EUR": ("EUROS", "CENTS")}


def _words(n: int) -> str:
    if n == 0:
        return "ZERO"
    parts = []
    for div, name in ((1_000_000_000, "BILLION"), (1_000_000, "MILLION"), (1_000, "THOUSAND")):
        if n >= div:
            parts.append(f"{_words(n // div)} {name}")
            n %= div
    if n >= 100:
        parts.append(f"{_ONES[n // 100]} HUNDRED")
        n %= 100
    if n:
        if parts:
            parts.append("AND")
        parts.append(_ONES[n] if n < 20 else (_TENS[n // 10] + (f"-{_ONES[n % 10]}" if n % 10 else "")))
    return " ".join(parts)


def amount_in_words(m: Money) -> str:
    """The way a factory writes it on its own documents: SAY US DOLLARS ONE HUNDRED AND TEN ONLY."""
    if m.minor < 0:
        raise Invalid("a debit note is never negative")
    unit, sub = _CURRENCY_WORDS.get(m.currency, (m.currency, "CENTS"))
    whole, cents = divmod(m.minor, 100)
    text = f"SAY {unit} {_words(whole)}"
    if cents:
        text += f" AND {sub} {_words(cents)}"
    return text + " ONLY"


BUYER = Party("Oakline Home Co.", "410 Harbor Way, Newark, NJ 07114, USA")
DECISION_DAYS = 7                       # a person has a week; then the controller is asked


def compose_reason(*, item_code: str, invoiced: int, packed: int | None, cartons: int | None,
                   units_per_carton: int | None, carton_numbers: str | None, packing_list_number: str | None,
                   invoice_number: str, received: int, received_on: date, warehouse: str, short: int) -> str:
    """The paragraph the factory reads: their own documents, quoted back, and the count."""
    if packed is not None and cartons and units_per_carton and packing_list_number:
        where = f" in cartons {carton_numbers}" if carton_numbers else ""
        pl = (f"Your packing list {packing_list_number} packs item {item_code}{where}: {cartons} cartons x "
              f"{units_per_carton} pcs = {packed} pcs. Its quantity column and your commercial invoice "
              f"{invoice_number} state {invoiced} pcs. ")
    else:
        pl = f"Your commercial invoice {invoice_number} bills {invoiced} pcs of item {item_code}. "
    count = (f"{warehouse or 'Our warehouse'} counted {received} pcs on {received_on.isoformat()}"
             + (", exactly what the cartons hold. " if packed == received else ". "))
    return (pl + count + f"The {short} pcs billed but never packed are not a loss in transit: we debit your "
            f"account with their invoiced value.")
