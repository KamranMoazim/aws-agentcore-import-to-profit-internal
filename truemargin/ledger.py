"""Double-entry bookkeeping for an importer, as pure rules.

Every journal entry has at least two lines, each a debit or a credit of a positive amount,
and the debits equal the credits. The books are kept in USD (the functional currency).
A line on a CNY payable also keeps the yuan amount, because that is what is owed and what
gets revalued at month end (day 18).

The database checks the same rules again at commit (db/migrations, ledger schema), so a
bug here cannot store an entry that does not balance.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from enum import Enum

from truemargin.money import EXPONENT, Money

FUNCTIONAL = "USD"
ACCOUNT_CODE = re.compile(r"^\d{4}$")
KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/-]{2,199}$")


class Side(str, Enum):
    DEBIT = "debit"
    CREDIT = "credit"

    @property
    def other(self) -> "Side":
        return Side.CREDIT if self is Side.DEBIT else Side.DEBIT


class AccountType(str, Enum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    REVENUE = "revenue"
    EXPENSE = "expense"

    @property
    def normal_side(self) -> Side:
        """Assets and expenses grow with debits; liabilities, equity and revenue with credits."""
        return Side.DEBIT if self in (AccountType.ASSET, AccountType.EXPENSE) else Side.CREDIT


@dataclass(frozen=True)
class Account:
    code: str
    name: str
    type: AccountType
    currency: str = FUNCTIONAL
    contra: bool = False          # sales discounts: a revenue account that grows with debits
    revalue: bool = False         # foreign-currency monetary item: revalued at month end (day 18)
    description: str = ""

    @property
    def normal_side(self) -> Side:
        side = self.type.normal_side
        return side.other if self.contra else side


# An importer's chart of accounts. Codes follow the usual ranges: 1xxx assets, 2xxx liabilities,
# 3xxx equity, 4xxx revenue, 5xxx cost of goods sold, 6xxx-7xxx operating and other expenses.
CHART: tuple[Account, ...] = (
    Account("1000", "Cash - Mercury checking", AccountType.ASSET),
    Account("1100", "Shopify payouts receivable", AccountType.ASSET,
            description="Sales collected by Shopify and not yet paid out to the bank"),
    Account("1200", "Supplier deposits", AccountType.ASSET,
            description="Prepayments to USD suppliers: the 30% T/T deposit before the goods are ours"),
    Account("1210", "Supplier deposits - CNY", AccountType.ASSET, currency="CNY",
            description="Deposits paid in yuan. A prepayment is not revalued: it will be settled in goods, not cash"),
    Account("1300", "Goods in transit", AccountType.ASSET,
            description="Goods we own (title passed at FOB) that have not reached the warehouse"),
    Account("1310", "Inventory", AccountType.ASSET, description="Goods in the warehouse at weighted average landed cost"),
    Account("1320", "Supplier claims receivable", AccountType.ASSET,
            description="What suppliers owe us: short shipments, debit notes"),
    Account("2000", "Accounts payable", AccountType.LIABILITY),
    Account("2010", "Accounts payable - CNY", AccountType.LIABILITY, currency="CNY", revalue=True,
            description="Yuan owed to Chinese factories. Revalued to USD at each month end"),
    Account("2100", "Accrued freight", AccountType.LIABILITY,
            description="Freight we owe but have not been billed for yet"),
    Account("2110", "Accrued duty and customs fees", AccountType.LIABILITY,
            description="Duty, MPF and HMF estimated at departure, before the entry summary"),
    Account("3000", "Owner's equity", AccountType.EQUITY),
    Account("3900", "Retained earnings", AccountType.EQUITY),
    Account("4000", "Product sales", AccountType.REVENUE),
    Account("4010", "Sales discounts", AccountType.REVENUE, contra=True),
    Account("4020", "Sales refunds", AccountType.REVENUE, contra=True),
    Account("4100", "Shipping charged to customers", AccountType.REVENUE),
    Account("5000", "Cost of goods sold", AccountType.EXPENSE),
    Account("5010", "Landed cost variance", AccountType.EXPENSE,
            description="Final freight and duty minus the estimate, for units already sold"),
    Account("5020", "Inventory shrink", AccountType.EXPENSE),
    Account("6100", "Outbound shipping", AccountType.EXPENSE),
    Account("6200", "Payment processing fees", AccountType.EXPENSE),
    Account("7000", "Foreign exchange (gain) loss - realized", AccountType.EXPENSE),
    Account("7010", "Foreign exchange (gain) loss - unrealized", AccountType.EXPENSE),
)

ACCOUNTS: dict[str, Account] = {a.code: a for a in CHART}


class Unbalanced(ValueError):
    pass


class Invalid(ValueError):
    pass


@dataclass(frozen=True)
class Line:
    """One side of an entry.

    `amount` is in the account's currency. `functional` is the same amount in USD; for a USD
    account the two are the same. For a CNY account the caller converts at a stated rate
    (see `to_functional`) so the conversion is visible, not hidden in the ledger.
    """
    account: str
    side: Side
    amount: Money
    functional: Money | None = None
    memo: str = ""
    po_number: str | None = None
    shipment_ref: str | None = None
    supplier_code: str | None = None
    sku: str | None = None

    @property
    def usd(self) -> Money:
        return self.functional if self.functional is not None else self.amount

    def signed_usd(self) -> int:
        return self.usd.minor if self.side is Side.DEBIT else -self.usd.minor

    def to_json(self) -> dict:
        out = {"account": self.account, "side": self.side.value, "currency": self.amount.currency,
               "amount_minor": self.amount.minor, "functional_minor": self.usd.minor}
        for k in ("memo", "po_number", "shipment_ref", "supplier_code", "sku"):
            v = getattr(self, k)
            if v:
                out[k] = v
        return out


@dataclass(frozen=True)
class Entry:
    key: str                      # idempotency key: the same business event always gets the same key
    entry_date: date
    description: str
    lines: tuple[Line, ...]
    source: str = "manual"        # what produced it: an event type, "manual", "reversal"
    source_ref: str = ""
    reversal_of: int | None = None
    meta: dict = field(default_factory=dict, compare=False)

    def request_hash(self) -> str:
        """SHA-256 of what the entry says. A replay with the same key must have the same hash."""
        body = {"entry_date": self.entry_date.isoformat(), "description": self.description,
                "source": self.source, "source_ref": self.source_ref, "reversal_of": self.reversal_of,
                "lines": [ln.to_json() for ln in self.lines]}
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def totals(self) -> tuple[Money, Money]:
        dr = sum(ln.usd.minor for ln in self.lines if ln.side is Side.DEBIT)
        cr = sum(ln.usd.minor for ln in self.lines if ln.side is Side.CREDIT)
        return Money(dr, FUNCTIONAL), Money(cr, FUNCTIONAL)


def to_functional(amount: Money, foreign_per_usd: Decimal) -> Money:
    """Convert a foreign amount to USD at a rate quoted as foreign units per 1 USD.

    ECB and the bank quote USD/CNY as yuan per dollar (7.1250), so 13,290.00 CNY at 7.1250
    is 1,865.26 USD. Rounded half-even to the cent, once, here.
    """
    if amount.currency == FUNCTIONAL:
        return amount
    if not isinstance(foreign_per_usd, Decimal) or foreign_per_usd <= 0:
        raise Invalid("rate must be a positive Decimal (foreign units per 1 USD)")
    major = amount.as_decimal() / foreign_per_usd
    cents = (major * (10 ** EXPONENT[FUNCTIONAL])).quantize(Decimal(1), ROUND_HALF_EVEN)
    return Money(int(cents), FUNCTIONAL)


def validate(entry: Entry, accounts: dict[str, Account] = ACCOUNTS) -> None:
    """Raise Invalid or Unbalanced. Same rules the database checks at commit."""
    if not KEY.match(entry.key):
        raise Invalid(f"idempotency key {entry.key!r} must be 3-200 characters of letters, digits and :._/-")
    if len(entry.lines) < 2:
        raise Invalid("an entry needs at least two lines")
    if not entry.description.strip():
        raise Invalid("an entry needs a description")
    sides = set()
    for i, ln in enumerate(entry.lines, 1):
        acct = accounts.get(ln.account)
        if acct is None:
            raise Invalid(f"line {i}: account {ln.account} is not in the chart")
        if ln.amount.currency != acct.currency:
            raise Invalid(f"line {i}: account {acct.code} {acct.name} is kept in {acct.currency}, "
                          f"not {ln.amount.currency}")
        if ln.amount.currency != FUNCTIONAL and ln.functional is None:
            raise Invalid(f"line {i}: a {ln.amount.currency} line needs its USD amount")
        if ln.amount.minor == 0 and acct.revalue and ln.usd.minor > 0:
            pass                                   # a revaluation: dollars move, the yuan owed don't (day 18)
        elif ln.amount.minor <= 0 or ln.usd.minor <= 0:
            raise Invalid(f"line {i}: amounts are positive; the side says which way it goes")
        if ln.usd.currency != FUNCTIONAL:
            raise Invalid(f"line {i}: the functional amount is in {FUNCTIONAL}")
        if ln.amount.currency == FUNCTIONAL and ln.functional is not None and ln.functional != ln.amount:
            raise Invalid(f"line {i}: a USD line has one amount")
        sides.add(ln.side)
    if sides != {Side.DEBIT, Side.CREDIT}:
        raise Unbalanced("an entry needs at least one debit and one credit")
    dr, cr = entry.totals()
    if dr != cr:
        raise Unbalanced(f"debits {dr} and credits {cr} differ by {Money(dr.minor - cr.minor, FUNCTIONAL)}")


def reverse(entry: Entry, entry_id: int, on: date, key: str | None = None, reason: str = "") -> Entry:
    """The correction for a posted entry: the same lines on the other side. Nothing is edited."""
    lines = tuple(Line(ln.account, ln.side.other, ln.amount, ln.functional, ln.memo, ln.po_number,
                       ln.shipment_ref, ln.supplier_code, ln.sku) for ln in entry.lines)
    text = f"Reversal of #{entry_id}: {entry.description}" + (f" ({reason})" if reason else "")
    return Entry(key or f"reversal:{entry_id}", on, text, lines, source="reversal",
                 source_ref=str(entry_id), reversal_of=entry_id)


@dataclass(frozen=True)
class Balance:
    account: Account
    debits: int
    credits: int

    @property
    def balance(self) -> int:
        """Positive on the account's normal side."""
        net = self.debits - self.credits
        return net if self.account.normal_side is Side.DEBIT else -net


def trial_balance(lines: list[Line], accounts: dict[str, Account] = ACCOUNTS) -> list[Balance]:
    """Debits and credits per account in USD. The two columns always total the same."""
    dr: dict[str, int] = {}
    cr: dict[str, int] = {}
    for ln in lines:
        target = dr if ln.side is Side.DEBIT else cr
        target[ln.account] = target.get(ln.account, 0) + ln.usd.minor
    codes = sorted(set(dr) | set(cr))
    return [Balance(accounts[c], dr.get(c, 0), cr.get(c, 0)) for c in codes]


def foreign_balances(lines: list[Line]) -> dict[str, Money]:
    """What is owed or held in each non-USD account, in its own currency (debit positive)."""
    out: dict[str, int] = {}
    cur: dict[str, str] = {}
    for ln in lines:
        if ln.amount.currency == FUNCTIONAL:
            continue
        sign = 1 if ln.side is Side.DEBIT else -1
        out[ln.account] = out.get(ln.account, 0) + sign * ln.amount.minor
        cur[ln.account] = ln.amount.currency
    return {a: Money(v, cur[a]) for a, v in out.items()}


# ---- JSON shape used by the API, events and fixtures ---------------------------------------

def line_from_json(d: dict, accounts: dict[str, Account] = ACCOUNTS) -> Line:
    acct = accounts.get(str(d["account"]))
    cur = d.get("currency") or (acct.currency if acct else FUNCTIONAL)
    if "amount_minor" in d:
        amount = Money(int(d["amount_minor"]), cur)
    else:
        amount = Money.of(str(d["amount"]), cur)
    functional = None
    if cur != FUNCTIONAL:
        if "functional_minor" in d:
            functional = Money(int(d["functional_minor"]), FUNCTIONAL)
        elif "functional" in d:
            functional = Money.of(str(d["functional"]), FUNCTIONAL)
        elif "rate" in d:
            functional = to_functional(amount, Decimal(str(d["rate"])))
    return Line(str(d["account"]), Side(d["side"]), amount, functional, d.get("memo", ""),
                d.get("po_number"), d.get("shipment_ref"), d.get("supplier_code"), d.get("sku"))


def from_json(d: dict, accounts: dict[str, Account] = ACCOUNTS) -> Entry:
    try:
        return Entry(key=d["key"], entry_date=date.fromisoformat(d["entry_date"]), description=d["description"],
                     lines=tuple(line_from_json(x, accounts) for x in d["lines"]),
                     source=d.get("source", "manual"), source_ref=d.get("source_ref", ""))
    except (KeyError, TypeError, ValueError) as e:
        raise Invalid(f"bad journal entry: {e}") from e


def to_json(entry: Entry, entry_id: int | None = None) -> dict:
    dr, cr = entry.totals()
    return {"id": entry_id, "key": entry.key, "entry_date": entry.entry_date.isoformat(),
            "description": entry.description, "source": entry.source, "source_ref": entry.source_ref,
            "reversal_of": entry.reversal_of, "debits": str(dr.as_decimal()), "credits": str(cr.as_decimal()),
            "lines": [ln.to_json() for ln in entry.lines]}
