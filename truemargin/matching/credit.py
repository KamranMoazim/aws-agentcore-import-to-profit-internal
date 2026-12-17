"""A supplier's credit balance, as entries that are only ever added.

    raised     an approved debit note: the supplier owes us this much
    applied    part of it taken off a purchase order we owe them on
    refunded   part of it paid back by T/T

The balance per supplier and currency is raised - applied - refunded. Two rules hold for
every debit note, and so for every balance:

- nothing is applied or refunded beyond what the note raised (the balance is never negative);
- each entry has a key, and a key is used once (an application retried after a timeout is
  the same application, not a second one).

The database enforces the same rules with a trigger (db/migrations/V012); this model is
what the property tests run thousands of sequences against.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from truemargin.money import Money

KINDS = ("raised", "applied", "refunded")


class CreditError(ValueError):
    pass


class Overdrawn(CreditError):
    pass


class Duplicate(CreditError):
    pass


@dataclass(frozen=True)
class Entry:
    key: str
    kind: str
    note: str
    supplier_code: str
    amount: Money
    po_number: str | None = None

    def __post_init__(self):
        if self.kind not in KINDS:
            raise CreditError(f"unknown entry kind {self.kind!r}")
        if self.amount.minor <= 0:
            raise CreditError("a credit entry is a positive amount")
        if (self.kind == "applied") != (self.po_number is not None):
            raise CreditError("an application names the PO it comes off, and only an application does")


@dataclass
class Ledger:
    entries: list[Entry] = field(default_factory=list)

    def _keys(self) -> set[str]:
        return {e.key for e in self.entries}

    def raised(self, note: str) -> Money | None:
        got = [e.amount for e in self.entries if e.note == note and e.kind == "raised"]
        return got[0] if got else None

    def remaining(self, note: str) -> Money:
        raised = self.raised(note)
        if raised is None:
            raise CreditError(f"{note} has raised no credit")
        used = sum(e.amount.minor for e in self.entries if e.note == note and e.kind != "raised")
        return Money(raised.minor - used, raised.currency)

    def balance(self, supplier_code: str, currency: str) -> Money:
        sign = {"raised": 1, "applied": -1, "refunded": -1}
        return Money(sum(sign[e.kind] * e.amount.minor for e in self.entries
                         if e.supplier_code == supplier_code and e.amount.currency == currency), currency)

    def _add(self, e: Entry) -> Entry:
        if e.key in self._keys():
            raise Duplicate(f"entry {e.key} is already on the ledger")
        self.entries.append(e)
        return e

    def raise_credit(self, note: str, supplier_code: str, amount: Money) -> Entry:
        if self.raised(note) is not None:
            raise Duplicate(f"{note} has already raised its credit")
        return self._add(Entry(f"{note}:raised", "raised", note, supplier_code, amount))

    def apply(self, note: str, po_number: str, amount: Money, key: str | None = None) -> Entry:
        return self._use("applied", note, amount, key or f"{note}:applied:{po_number}", po_number)

    def refund(self, note: str, amount: Money, reference: str) -> Entry:
        return self._use("refunded", note, amount, f"{note}:refunded:{reference}", None)

    def _use(self, kind: str, note: str, amount: Money, key: str, po: str | None) -> Entry:
        left = self.remaining(note)
        if amount.currency != left.currency:
            raise CreditError(f"{note} is a {left.currency} credit, not {amount.currency}")
        if key in self._keys():
            raise Duplicate(f"entry {key} is already on the ledger")
        if amount.minor > left.minor:
            raise Overdrawn(f"{amount} is more than the {left} left on {note}")
        supplier = next(e.supplier_code for e in self.entries if e.note == note)
        return self._add(Entry(key, kind, note, supplier, amount, po))
