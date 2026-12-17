"""The things a payment run is made of. Money is integer minor units (truemargin.money)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum

from truemargin.money import Money


class Rail(str, Enum):
    """How the money would move.

    ACH goes to the bank as an approval request (Mercury request-send-money): TrueMargin asks,
    a person in the bank releases. A factory wire is a prepared instruction a person keys in
    at the bank: the API takes US dollars only, and a CNY wire has no API path at all here.
    """
    ACH = "ach"
    WIRE_INSTRUCTION = "wire_instruction"


class SourceKind(str, Enum):
    PO_INSTALMENT = "po_instalment"     # a deposit or balance from the PO's payment terms
    BILL = "bill"                        # a forwarder's or broker's invoice


@dataclass(frozen=True)
class Payable:
    """Something we owe. The run builder decides if it is due, payable now, or held."""
    source_kind: SourceKind
    source_ref: str                     # "PO-1042/balance", "BILL/KEYSTONE/KCB-26-4471"
    payee_code: str
    amount: Money
    due: str                            # on_order, against_bl_copy, date
    due_date: date | None               # None while the event it waits for has not happened
    memo: str
    invoice_number: str | None = None   # bills only, as printed
    invoice_date: date | None = None
    po_number: str | None = None
    kind: str = ""                      # deposit, balance, bill


@dataclass(frozen=True)
class PayeeAccount:
    """One version of where a payee is paid. Full account numbers never live in TrueMargin:
    the bank holds them in its recipient record; we keep the last four and the recipient id."""
    payee_code: str
    version: int
    rail: Rail
    currency: str
    account_last4: str
    entered_by: str
    entered_at: datetime
    source: str                          # supplier_file, email, portal, phone
    bank_name: str = ""
    swift: str | None = None
    routing_last4: str | None = None
    mercury_recipient_id: str | None = None
    verified_by: str | None = None
    verified_at: datetime | None = None

    @property
    def verified(self) -> bool:
        return bool(self.verified_by) and self.verified_by != self.entered_by


@dataclass(frozen=True)
class Hold:
    code: str
    message: str


@dataclass(frozen=True)
class PaymentItem:
    item_key: str                       # same as the payable's source_ref
    source_kind: SourceKind
    payee_code: str
    amount: Money
    due_date: date | None
    memo: str
    rail: Rail | None
    account_version: int | None
    idempotency_key: str
    holds: tuple[Hold, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.holds


@dataclass(frozen=True)
class Skipped:
    """A payable the run did not take, and why (not due yet, already in another run)."""
    source_ref: str
    reason: str


@dataclass
class PaymentRun:
    run_ref: str
    run_date: date
    items: list[PaymentItem] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)

    @property
    def ready(self) -> list[PaymentItem]:
        return [i for i in self.items if i.ready]

    @property
    def held(self) -> list[PaymentItem]:
        return [i for i in self.items if not i.ready]

    def totals(self, ready_only: bool = True) -> dict[str, Money]:
        out: dict[str, Money] = {}
        for i in (self.ready if ready_only else self.items):
            out[i.amount.currency] = out.get(i.amount.currency, Money.zero(i.amount.currency)) + i.amount
        return out
