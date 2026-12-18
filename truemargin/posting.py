"""Posting rules: every event in a container's life becomes a journal entry.

A rule is data: which facts it needs from the books, which amounts it works out, and a
template of lines (account, side, amount). The only code per rule is the arithmetic that
turns an event and the books into named amounts. `entry_for` fills the template and returns
an Entry that `ledger.validate` accepts, or raises.

Events come from EventBridge (source "truemargin", the detail-type names the rule). The
idempotency key is the event's own business ID, so a redelivered event posts once.

    Deposit Paid          Dr Supplier deposits          Cr Cash
    Loaded On Board       Dr Goods in transit           Cr Supplier deposits, Cr Accounts payable
    Costs Accrued         Dr Goods in transit           Cr Accrued freight, Cr Accrued duty
    Freight Billed        Dr Accrued freight (+ variance to stock)  Cr Accounts payable
    Entry Summary Filed   Dr Accrued duty (+ variance to stock)     Cr Accounts payable
    Goods Received        Dr Inventory, Dr Supplier claims          Cr Goods in transit
    Balance Paid          Dr Accounts payable           Cr Cash
    Supplier Bill Paid    Dr Accounts payable           Cr Cash             (day 26: a freight or broker bill)
    Supplier Credit Applied  Dr Accounts payable (next PO)  Cr Supplier claims  (day 13: a debit note used)
    Supplier Claim Rejected  Dr Inventory               Cr Supplier claims  (day 13: the short units cost what was paid)

"Stock" is Goods in transit until the shipment's receipt is on the books, then Inventory.
Day 19 moves the part of a variance that belongs to units already sold to Landed cost variance.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Callable, Protocol

from truemargin import fx, ledger
from truemargin.ledger import FUNCTIONAL, Entry, Line, Side
from truemargin.money import Money

SOURCE = "truemargin"
RATE_MAX_AGE_DAYS = 7            # an ECB rate older than a week is a gap in the data, not a rate

# Accounts named by role, then by currency where the role has one account per currency.
ROLES: dict[str, dict[str, str]] = {
    "cash": {"USD": "1000"},
    "deposits": {"USD": "1200", "CNY": "1210"},
    "payables": {"USD": "2000", "CNY": "2010"},
    "transit": {"USD": "1300"},
    "inventory": {"USD": "1310"},
    "claims": {"USD": "1320"},
    "accrued_freight": {"USD": "2100"},
    "accrued_duty": {"USD": "2110"},
    "fx_realized": {"USD": "7000"},
}


class NotReady(Exception):
    """The event needs one that hasn't been posted yet. EventBridge retries; order sorts itself out."""


class Unsupported(ValueError):
    pass


class EventReused(ValueError):
    """The same event ID came back saying something else: a producer bug, never a redelivery."""


@dataclass(frozen=True)
class Event:
    id: str                 # business ID from the producer (detail.event_id), else the EventBridge id
    type: str               # EventBridge detail-type
    detail: dict

    @property
    def key(self) -> str:
        return f"event:{self.id}"

    def content_hash(self) -> str:
        body = json.dumps({"type": self.type, "detail": self.detail}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(body.encode()).hexdigest()

    @classmethod
    def from_eventbridge(cls, ev: dict) -> "Event":
        if ev.get("source") != SOURCE:
            raise Unsupported(f"source {ev.get('source')!r} is not {SOURCE}")
        detail = ev.get("detail") or {}
        return cls(str(detail.get("event_id") or ev["id"]), ev["detail-type"], detail)


class Facts(Protocol):
    """What a rule may ask the books. Amounts are USD unless `foreign` is asked."""

    def balance(self, account: str, **dims) -> Money: ...
    def foreign(self, account: str, **dims) -> Money: ...
    def posted(self, event_type: str, ref: str) -> bool: ...
    def rate(self, currency: str, on: date) -> Decimal | None: ...


class LinesFacts:
    """Facts from a list of lines already posted (tests, and a dry run of a whole journal)."""

    def __init__(self, entries: list[Entry] | None = None, rates: dict[str, dict[date, Decimal]] | None = None):
        self.entries: list[Entry] = list(entries or [])
        self.rates = rates or {}

    def _lines(self, account: str, dims: dict) -> list[Line]:
        return [ln for e in self.entries for ln in e.lines if ln.account == account
                and all(getattr(ln, k) == v for k, v in dims.items())]

    def balance(self, account: str, **dims) -> Money:
        tb = ledger.trial_balance(self._lines(account, dims))
        return Money(tb[0].balance if tb else 0, FUNCTIONAL)

    def foreign(self, account: str, **dims) -> Money:
        acct = ledger.ACCOUNTS[account]
        sign = 1 if acct.normal_side is Side.DEBIT else -1
        net = sum((1 if ln.side is Side.DEBIT else -1) * ln.amount.minor for ln in self._lines(account, dims))
        return Money(sign * net, acct.currency)

    def posted(self, event_type: str, ref: str) -> bool:
        return any(e.source == event_type and e.source_ref == ref for e in self.entries)

    def rate(self, currency: str, on: date) -> Decimal | None:
        """The last rate published on or before `on`, within a week (as the database lookup)."""
        known = [d for d in self.rates.get(currency, {}) if d <= on and (on - d).days <= RATE_MAX_AGE_DAYS]
        return self.rates[currency][max(known)] if known else None


@dataclass(frozen=True)
class LineTemplate:
    """One line of a rule. `amount` names a value the rule computed; a missing or zero value
    drops the line. side "variance" is a debit when the amount is positive, a credit when negative."""
    role: str
    side: str
    amount: str
    currency: str = FUNCTIONAL          # or the name of a detail field, such as "currency"
    each: str | None = None             # repeat per item of this list in the computed values
    memo: str = ""


@dataclass(frozen=True)
class Rule:
    type: str
    description: str                    # str.format over the detail
    date_field: str
    compute: Callable[[dict, Facts], dict]
    lines: tuple[LineTemplate, ...]
    dims: tuple[str, ...] = ("po_number", "shipment_ref", "supplier_code")


# ---- the arithmetic per rule -------------------------------------------------------------

def _money(d: dict, field_: str, currency: str) -> Money:
    v = d.get(field_)
    if v is None:
        raise ledger.Invalid(f"{field_} is required")
    return Money.of(str(v), currency)


def _usd_line(foreign: Money, usd: Money) -> dict:
    """A value for the template: the amount in its currency and in USD."""
    return {"amount": foreign, "usd": usd}


def _deposit_paid(d: dict, facts: Facts) -> dict:
    cur = d["currency"]
    amount = _money(d, "amount", cur)
    usd = amount if cur == FUNCTIONAL else _money(d, "usd_paid", FUNCTIONAL)
    return {"deposit": _usd_line(amount, usd), "cash": _usd_line(usd, usd)}


def _rate(d: dict, facts: Facts) -> Decimal:
    """The rate on the invoice date. A rate on the event (a contracted rate) wins; otherwise the
    ECB reference rate in force on rate_date, from the rates the FX job stores."""
    if d.get("rate"):
        return Decimal(str(d["rate"]))
    if not d.get("rate_date"):
        raise ledger.Invalid(f"{d.get('po_number')}: a {d.get('currency')} balance needs rate_date (the invoice date)")
    on = date.fromisoformat(d["rate_date"])
    rate = facts.rate(d["currency"], on)
    if rate is None:
        raise NotReady(f"{d.get('po_number')}: no USD/{d['currency']} rate on or before {on} yet")
    return rate


def _loaded(d: dict, facts: Facts) -> dict:
    """Title passes at FOB: the goods are ours. Per PO, the deposit (at what it cost) and the
    balance (at the rate on the booking date) together are the goods in transit."""
    pos = []
    for p in d["pos"]:
        cur = p["currency"]
        goods = _money(p, "goods_value", cur)
        dep_acct = ROLES["deposits"][cur]
        dep_foreign = facts.foreign(dep_acct, po_number=p["po_number"])
        dep_usd = facts.balance(dep_acct, po_number=p["po_number"])
        if "deposit" in p:                       # the PO's deposit terms: wait until it's on the books
            expected = _money(p, "deposit", cur)
            if dep_foreign.minor < expected.minor:
                raise NotReady(f"{p['po_number']}: {dep_foreign} of the {expected} deposit is on the books")
            if dep_foreign.minor > expected.minor:
                raise ledger.Invalid(f"{p['po_number']}: deposits on the books ({dep_foreign}) exceed the "
                                     f"{expected} the PO asks for")
        balance = goods - dep_foreign
        if balance.minor < 0:
            raise ledger.Invalid(f"{p['po_number']}: deposits on the books ({dep_foreign}) exceed the goods ({goods})")
        bal_usd = balance if cur == FUNCTIONAL else ledger.to_functional(balance, _rate(p, facts))
        pos.append({**p, "transit": _usd_line(dep_usd + bal_usd, dep_usd + bal_usd),
                    "deposit": _usd_line(dep_foreign, dep_usd), "payable": _usd_line(balance, bal_usd)})
    return {"pos": pos}


def _accrued(d: dict, facts: Facts) -> dict:
    freight = _money(d, "freight", FUNCTIONAL)
    duty = sum((_money(d, k, FUNCTIONAL) for k in ("duty", "mpf", "hmf") if k in d), Money(0, FUNCTIONAL))
    return {"transit": _usd_line(freight + duty, freight + duty),
            "freight": _usd_line(freight, freight), "duty": _usd_line(duty, duty)}


def _clear(accrual_role: str, actual: Money, shipment_ref: str, final: bool, facts: Facts) -> dict:
    """The bill replaces the estimate. Clear the accrual (all of it on the final bill), owe the
    bill, and put the difference on the goods: in transit, or in the warehouse once received."""
    if not facts.posted("Costs Accrued", shipment_ref):
        raise NotReady(f"{shipment_ref}: the departure estimate isn't on the books yet")
    accrued = facts.balance(ROLES[accrual_role][FUNCTIONAL], shipment_ref=shipment_ref)
    cleared = accrued if final else Money(min(accrued.minor, actual.minor), FUNCTIONAL)
    variance = actual - cleared
    stock = "inventory" if facts.posted("Goods Received", shipment_ref) else "transit"
    return {"accrual": _usd_line(cleared, cleared), "payable": _usd_line(actual, actual),
            "variance": _usd_line(variance, variance), "stock_role": stock}


def _freight_billed(d: dict, facts: Facts) -> dict:
    return _clear("accrued_freight", _money(d, "amount", FUNCTIONAL), d["shipment_ref"], bool(d.get("final", True)),
                  facts)


def _entry_summary(d: dict, facts: Facts) -> dict:
    actual = sum((_money(d, k, FUNCTIONAL) for k in ("duty", "mpf", "hmf") if k in d), Money(0, FUNCTIONAL))
    return _clear("accrued_duty", actual, d["shipment_ref"], True, facts)


def _received(d: dict, facts: Facts) -> dict:
    for before in ("Loaded On Board", "Costs Accrued"):         # else they'd land in transit after the receipt
        if not facts.posted(before, d["shipment_ref"]):
            raise NotReady(f"{d['shipment_ref']}: {before} isn't on the books yet")
    git = facts.balance("1300", shipment_ref=d["shipment_ref"])
    if git.minor <= 0:
        raise NotReady(f"{d['shipment_ref']} has no goods in transit on the books yet")
    claims = []
    for s in d.get("short", []):
        amount = _money(s, "claim_amount", FUNCTIONAL)
        claims.append({**s, "claim": _usd_line(amount, amount)})
    total = sum((c["claim"]["usd"] for c in claims), Money(0, FUNCTIONAL))
    if total.minor > git.minor:
        raise ledger.Invalid(f"claims {total} exceed the goods in transit {git}")
    return {"transit": _usd_line(git, git), "inventory": _usd_line(git - total, git - total), "claims": claims}


def _balance_paid(d: dict, facts: Facts) -> dict:
    """Pay what's owed. A yuan balance comes off the payable at what the books carry it at
    (booked, then revalued each month end); the dollars that left the bank minus that is the
    realized FX gain or loss."""
    cur = d["currency"]
    amount = _money(d, "amount", cur)
    payable = ROLES["payables"][cur]
    owed = facts.foreign(payable, po_number=d["po_number"])
    if owed.minor < amount.minor:
        raise NotReady(f"{d['po_number']}: {owed} owed on the books, {amount} paid; the goods aren't on board yet")
    if cur == FUNCTIONAL:
        return {"payable": _usd_line(amount, amount), "cash": _usd_line(amount, amount)}
    paid = _money(d, "usd_paid", FUNCTIONAL)          # what the bank charged, at its rate that day
    carried = fx.carrying_share(facts.balance(payable, po_number=d["po_number"]), owed, amount)
    return {"payable": _usd_line(amount, carried), "cash": _usd_line(paid, paid),
            "fx": _usd_line(paid - carried, paid - carried)}


def _bill_paid(d: dict, facts: Facts) -> dict:
    """A forwarder's or broker's bill paid from the bank (day 26). Bills are in dollars; the payable
    was booked by Freight Billed or Entry Summary Filed under the vendor's supplier_code."""
    cur = d["currency"]
    if cur != FUNCTIONAL:
        raise ledger.Invalid(f"{d.get('bill_ref')}: a bill paid in {cur}; bills are paid in {FUNCTIONAL}")
    amount = _money(d, "amount", cur)
    owed = facts.balance(ROLES["payables"][cur], supplier_code=d["supplier_code"])
    if owed.minor < amount.minor:
        raise NotReady(f"{d['supplier_code']}: {owed} owed on the books, {amount} paid; the bill isn't booked yet")
    return {"payable": _usd_line(amount, amount), "cash": _usd_line(amount, amount)}


def _claim_on_books(d: dict, facts: Facts, po_field: str) -> Money:
    """The debit note's amount, once the claim it settles is on the books (Goods Received)."""
    if d["currency"] != FUNCTIONAL:
        raise ledger.Invalid(f"{d.get('note_number')}: claims are booked in {FUNCTIONAL}, the note is in "
                             f"{d['currency']}; a person books it")
    amount = _money(d, "amount", FUNCTIONAL)
    claimed = facts.balance(ROLES["claims"][FUNCTIONAL], po_number=d[po_field])
    if claimed.minor < amount.minor:
        raise NotReady(f"{d[po_field]}: {claimed} claimed on the books, the note is for {amount}")
    return amount


def _credit_applied(d: dict, facts: Facts) -> dict:
    """The credit comes off what we owe the supplier on another PO. Waits until that PO's payable
    exists (its Loaded On Board), so its Balance Paid is the smaller figure."""
    amount = _claim_on_books(d, facts, "from_po_number")
    owed = facts.foreign(ROLES["payables"][FUNCTIONAL], po_number=d["po_number"])
    if owed.minor < amount.minor:
        raise NotReady(f"{d['po_number']}: {owed} owed on the books, the credit is {amount}")
    return {"payable": _usd_line(amount, amount),
            "claims": [{"po_number": d["from_po_number"], "claim": _usd_line(amount, amount)}]}


def _claim_rejected(d: dict, facts: Facts) -> dict:
    """Nobody pays the claim back: the units that did arrive cost what was paid for all of them."""
    amount = _claim_on_books(d, facts, "po_number")
    return {"inventory": _usd_line(amount, amount), "claim": _usd_line(amount, amount)}


L = LineTemplate

RULES: dict[str, Rule] = {r.type: r for r in (
    Rule("Deposit Paid", "Deposit to {supplier_code} for {po_number}", "paid_on", _deposit_paid, (
        L("deposits", "debit", "deposit", currency="currency", memo="Prepayment: not our goods yet"),
        L("cash", "credit", "cash", memo="T/T from the bank"))),
    Rule("Loaded On Board", "{shipment_ref} loaded on board, B/L {bl_number}: title passes (FOB)", "on_board_date",
         _loaded, (
        L("transit", "debit", "transit", each="pos", memo="Goods in transit"),
        L("deposits", "credit", "deposit", currency="currency", each="pos", memo="Deposit applied"),
        L("payables", "credit", "payable", currency="currency", each="pos", memo="Balance owed against the B/L"))),
    Rule("Costs Accrued", "Freight and duty estimated for {shipment_ref} at departure", "accrued_on", _accrued, (
        L("transit", "debit", "transit", memo="Estimated landed costs"),
        L("accrued_freight", "credit", "freight", memo="Estimate until the forwarder bills"),
        L("accrued_duty", "credit", "duty", memo="Estimate until the entry summary"))),
    Rule("Freight Billed", "{vendor} bill {bill_ref} for {shipment_ref}", "billed_on", _freight_billed, (
        L("accrued_freight", "debit", "accrual", memo="Accrual cleared by the bill"),
        L("$stock_role", "variance", "variance", memo="Bill minus estimate"),
        L("payables", "credit", "payable", memo="Owed to the forwarder"))),
    Rule("Entry Summary Filed", "Entry {entry_number} for {shipment_ref}: duty, MPF, HMF", "filed_on", _entry_summary, (
        L("accrued_duty", "debit", "accrual", memo="Accrual cleared by the 7501"),
        L("$stock_role", "variance", "variance", memo="Entry summary minus estimate"),
        L("payables", "credit", "payable", memo="Owed to the broker for duty and fees"))),
    Rule("Goods Received", "{shipment_ref} received at the warehouse", "received_on", _received, (
        L("inventory", "debit", "inventory", memo="Into stock at landed cost"),
        L("claims", "debit", "claim", each="claims", memo="Short shipped: claim on the supplier"),
        L("transit", "credit", "transit", memo="Out of transit"))),
    Rule("Balance Paid", "Balance to {supplier_code} for {po_number}", "paid_on", _balance_paid, (
        L("payables", "debit", "payable", currency="currency"),
        L("cash", "credit", "cash", memo="T/T from the bank"),
        L("fx_realized", "variance", "fx", memo="Realized FX: dollars paid minus dollars carried"))),
    Rule("Supplier Bill Paid", "Bill {bill_ref} paid to {supplier_code}", "paid_on", _bill_paid, (
        L("payables", "debit", "payable", currency="currency", memo="Bill paid"),
        L("cash", "credit", "cash", memo="Released in the bank"))),
    Rule("Supplier Credit Applied", "Debit note {note_number} taken off {po_number}", "applied_on", _credit_applied, (
        L("payables", "debit", "payable", memo="Credit used against this PO's balance"),
        L("claims", "credit", "claim", each="claims", memo="Claim settled by the supplier's credit"))),
    Rule("Supplier Claim Rejected", "Debit note {note_number} rejected", "rejected_on", _claim_rejected, (
        L("inventory", "debit", "inventory", memo="Short units: the rest carry what was paid"),
        L("claims", "credit", "claim", memo="Claim dropped"))),
)}


# ---- filling the template ------------------------------------------------------------------

def _dims(rule: Rule, *scopes: dict) -> dict:
    out = {}
    for k in rule.dims:
        for s in scopes:
            if s.get(k):
                out[k] = s[k]
    return out


def _account(role: str, currency: str, values: dict) -> str:
    if role.startswith("$"):
        role = values[role[1:]]
    try:
        return ROLES[role][currency]
    except KeyError:
        raise Unsupported(f"no {role} account in {currency}") from None


def entry_for(event: Event, facts: Facts) -> Entry:
    rule = RULES.get(event.type)
    if rule is None:
        raise Unsupported(f"no posting rule for {event.type!r}")
    d = event.detail
    try:
        values = rule.compute(d, facts)
        on = date.fromisoformat(d[rule.date_field])
        description = rule.description.format_map(_Blank(d))
    except KeyError as e:
        raise ledger.Invalid(f"{event.type}: {e.args[0]} is required") from e
    lines: list[Line] = []
    for t in rule.lines:
        scopes = values[t.each] if t.each else [values]
        for scope in scopes:
            v = scope.get(t.amount)
            if not v or v["usd"].minor == 0:
                continue
            amount, usd = v["amount"], v["usd"]
            side = Side(t.side) if t.side != "variance" else (Side.DEBIT if usd.minor > 0 else Side.CREDIT)
            if t.side == "variance":
                amount, usd = Money(abs(amount.minor), amount.currency), Money(abs(usd.minor), usd.currency)
            currency = FUNCTIONAL if t.currency == FUNCTIONAL else (scope.get(t.currency) or d.get(t.currency))
            if amount.currency != currency:
                raise ledger.Invalid(f"{t.amount} is in {amount.currency}, the line is in {currency}")
            dims = _dims(rule, d, scope)
            lines.append(Line(_account(t.role, currency, values), side, amount,
                              usd if currency != FUNCTIONAL else None, t.memo, dims.get("po_number"),
                              dims.get("shipment_ref"), dims.get("supplier_code"), scope.get("sku")))
    entry = Entry(event.key, on, description, tuple(lines), source=event.type,
                  source_ref=str(d.get("shipment_ref") or d.get("po_number") or ""),
                  meta={"event_hash": event.content_hash()})
    ledger.validate(entry)
    return entry


class _Blank(dict):
    def __missing__(self, key):
        return "?"


@dataclass
class Journal:
    """Run a list of events through the rules in order, with facts from what was posted so far."""
    entries: list[Entry] = field(default_factory=list)
    rates: dict[str, dict[date, Decimal]] = field(default_factory=dict)

    def post(self, event: Event) -> Entry:
        for x in self.entries:                       # answered from the key, before the rule runs again
            if x.key == event.key:
                if x.meta.get("event_hash") != event.content_hash():
                    raise EventReused(f"event {event.id} was posted with other content")
                return x
        e = entry_for(event, LinesFacts(self.entries, self.rates))
        self.entries.append(e)
        return e
