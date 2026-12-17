"""Day 20: what goes to QuickBooks, and how to tell whether it got there.

TrueMargin keeps the detail: every order, every landed cost layer, every yuan. QuickBooks gets
a summary the accountant can close the month with: one journal entry per business day, one
line per QuickBooks account (and per vendor on accounts payable), netted. A day with 40
Shopify orders is one journal in QuickBooks, not 40, and the line memo points back to the
TrueMargin entries it came from.

Once a summary is sent it never changes. An entry posted late for a day already sent goes in
the next summary for that day (TM-20261228-02), the way the ledger itself never edits an entry.

Nothing here talks to QuickBooks or the database. It builds the journal, names it (DocNumber
and requestid), turns it into the JournalEntry body, and decides whether a journal found in
QuickBooks is ours.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Iterable

DEBIT, CREDIT = "debit", "credit"
DOC_PREFIX = "TM"
DOC_NUMBER_MAX = 21          # QuickBooks DocNumber limit
REQUEST_ID_MAX = 50          # QuickBooks requestid limit (36 in a batch call; we don't batch)
_DOC_RE = re.compile(r"^TM-\d{8}-\d{2}$")


class NotMapped(Exception):
    """A TrueMargin account or supplier has no QuickBooks counterpart yet. Nothing is sent."""

    def __init__(self, what: str, codes: list[str]):
        super().__init__(f"no QuickBooks {what} for {', '.join(codes)}")
        self.what, self.codes = what, codes


@dataclass(frozen=True)
class LedgerLine:
    entry_id: int
    entry_date: date
    account_code: str
    side: str
    functional_minor: int
    supplier_code: str | None = None


@dataclass(frozen=True)
class AccountMap:
    """TrueMargin account -> QuickBooks account. Several of ours may share one of theirs."""
    account_code: str
    qbo_account_id: str
    qbo_name: str
    needs_vendor: bool = False        # Accounts Payable lines in QuickBooks must name a vendor


@dataclass(frozen=True)
class JournalLine:
    qbo_account_id: str
    qbo_name: str
    posting_type: str                 # "Debit" or "Credit"
    amount_minor: int
    accounts: tuple[str, ...]         # the TrueMargin accounts summed into this line
    vendor_id: str | None = None

    @property
    def amount(self) -> Decimal:
        return Decimal(self.amount_minor).scaleb(-2)


@dataclass(frozen=True)
class Journal:
    txn_date: date
    seq: int
    lines: tuple[JournalLine, ...]
    entry_ids: tuple[int, ...]

    @property
    def doc_number(self) -> str:
        return doc_number(self.txn_date, self.seq)

    @property
    def total_minor(self) -> int:
        return sum(ln.amount_minor for ln in self.lines if ln.posting_type == "Debit")

    def payload(self) -> dict:
        """A stable, JSON-ready form: what the outbox stores and hashes."""
        return {"txn_date": self.txn_date.isoformat(), "seq": self.seq, "doc_number": self.doc_number,
                "entry_ids": list(self.entry_ids),
                "lines": [{"qbo_account_id": ln.qbo_account_id, "qbo_name": ln.qbo_name,
                           "posting_type": ln.posting_type, "amount_minor": ln.amount_minor,
                           "accounts": list(ln.accounts), "vendor_id": ln.vendor_id} for ln in self.lines]}

    @classmethod
    def from_payload(cls, p: dict) -> "Journal":
        return cls(date.fromisoformat(p["txn_date"]), int(p["seq"]),
                   tuple(JournalLine(ln["qbo_account_id"], ln["qbo_name"], ln["posting_type"], int(ln["amount_minor"]),
                                     tuple(ln["accounts"]), ln.get("vendor_id")) for ln in p["lines"]),
                   tuple(int(i) for i in p["entry_ids"]))


def doc_number(txn_date: date, seq: int) -> str:
    if not 1 <= seq <= 99:
        raise ValueError("at most 99 summaries for one day")
    out = f"{DOC_PREFIX}-{txn_date:%Y%m%d}-{seq:02d}"
    assert len(out) <= DOC_NUMBER_MAX
    return out


def valid_doc_number(s: str) -> bool:
    return bool(_DOC_RE.match(s))


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def request_id(doc: str, phash: str) -> str:
    """Fixed when the outbox row is written, and reused on every retry of that row.

    QuickBooks answers a repeated requestid with the response it gave the first time, without
    doing the work again. A new requestid on a retry would be a new journal."""
    rid = f"truemargin-{doc.lower()}-{phash[:16]}"
    assert len(rid) <= REQUEST_ID_MAX
    return rid


def summarize(lines: Iterable[LedgerLine], txn_date: date, seq: int, accounts: dict[str, AccountMap],
              vendors: dict[str, str]) -> Journal | None:
    """Net the day's lines per QuickBooks account (and vendor where one is needed).

    Returns None when everything nets to zero. Raises NotMapped, naming every gap at once,
    when an account or a supplier on a payables line has no QuickBooks counterpart."""
    lines = [ln for ln in lines if ln.entry_date == txn_date]
    missing = sorted({ln.account_code for ln in lines if ln.account_code not in accounts})
    if missing:
        raise NotMapped("account", missing)
    need = [ln for ln in lines if accounts[ln.account_code].needs_vendor]
    no_supplier = sorted({str(ln.entry_id) for ln in need if not ln.supplier_code})
    if no_supplier:
        raise NotMapped("vendor (no supplier on the line) in entries", no_supplier)
    missing_v = sorted({ln.supplier_code for ln in need if ln.supplier_code not in vendors})
    if missing_v:
        raise NotMapped("vendor", missing_v)

    net: dict[tuple[str, str | None], int] = defaultdict(int)
    names: dict[tuple[str, str | None], set[str]] = defaultdict(set)
    for ln in lines:
        m = accounts[ln.account_code]
        key = (m.qbo_account_id, vendors[ln.supplier_code] if m.needs_vendor else None)
        net[key] += ln.functional_minor if ln.side == DEBIT else -ln.functional_minor
        names[key].add(ln.account_code)
    by_id = {m.qbo_account_id: m.qbo_name for m in accounts.values()}
    out = []
    for key in sorted(net, key=lambda k: (k[0], k[1] or "")):
        amount = net[key]
        if amount == 0:
            continue
        out.append(JournalLine(key[0], by_id[key[0]], "Debit" if amount > 0 else "Credit", abs(amount),
                               tuple(sorted(names[key])), key[1]))
    debits = sum(ln.amount_minor for ln in out if ln.posting_type == "Debit")
    credits = sum(ln.amount_minor for ln in out if ln.posting_type == "Credit")
    if debits != credits:
        raise ValueError(f"the summary for {txn_date} does not balance: {debits} vs {credits}")
    if not out:
        return None
    return Journal(txn_date, seq, tuple(out), tuple(sorted({ln.entry_id for ln in lines})))


def _entry_span(ids: tuple[int, ...]) -> str:
    return ", ".join(str(i) for i in ids) if len(ids) <= 6 else f"{ids[0]} to {ids[-1]} ({len(ids)} entries)"


def private_note(j: Journal, rid: str) -> str:
    return f"TrueMargin daily summary {j.doc_number}; request {rid}; entries {_entry_span(j.entry_ids)}"[:4000]


def body(j: Journal, rid: str) -> dict:
    """The JournalEntry create body. Amounts are Decimal: dumps() writes them as JSON numbers."""
    out_lines = []
    for i, ln in enumerate(j.lines, start=1):
        detail = {"PostingType": ln.posting_type, "AccountRef": {"value": ln.qbo_account_id, "name": ln.qbo_name}}
        if ln.vendor_id:
            detail["Entity"] = {"Type": "Vendor", "EntityRef": {"value": ln.vendor_id}}
        out_lines.append({"Id": str(i), "DetailType": "JournalEntryLineDetail", "Amount": ln.amount,
                          "Description": f"TrueMargin {' + '.join(ln.accounts)}",
                          "JournalEntryLineDetail": detail})
    return {"TxnDate": j.txn_date.isoformat(), "DocNumber": j.doc_number, "PrivateNote": private_note(j, rid),
            "Line": out_lines}


def dumps(obj) -> bytes:
    """json.dumps, with Decimal written as a number (never through a float)."""
    marked = json.dumps(obj, default=lambda d: f"__DEC__{d}__" if isinstance(d, Decimal) else str(d),
                        separators=(",", ":"))
    return re.sub(r'"__DEC__(-?[0-9]+(?:\.[0-9]+)?)__"', r"\1", marked).encode()


@dataclass(frozen=True)
class Found:
    """What a lookup by DocNumber found, judged against the journal we meant to send."""
    ours: list[dict] = field(default_factory=list)
    others: list[dict] = field(default_factory=list)

    @property
    def one(self) -> dict | None:
        return self.ours[0] if len(self.ours) == 1 else None


def judge(found: list[dict], j: Journal, rid: str) -> Found:
    """QuickBooks doesn't keep DocNumber unique: a person can type TM-20261228-01 too. A journal
    is ours only if its note carries our requestid, and it says what we meant to send."""
    ours, others = [], []
    for je in found:
        same = (rid in (je.get("PrivateNote") or "")
                and je.get("TxnDate") == j.txn_date.isoformat()
                and Decimal(str(je.get("TotalAmt", "0"))) == Decimal(j.total_minor).scaleb(-2))
        (ours if same else others).append(je)
    return Found(ours, others)
