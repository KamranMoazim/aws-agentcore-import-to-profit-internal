"""Foreign exchange on the books (day 18). Pure: no AWS, no database.

Three moments for a yuan payable:

1. **Booked** at the ECB rate on the invoice date (the day the obligation arose). The line on
   2010 keeps CNY 31,010.00 and its dollar value then.
2. **Revalued** at each month end while it's still owed: the yuan don't change, their dollar
   value does. The difference is an unrealized gain or loss (7010), and the 2010 line carries
   CNY 0.00 with the dollar difference. Not reversed the next day: 2010's dollar balance is
   always what the yuan were last worth.
3. **Paid** at the bank's rate on the day. The payable comes off at its carrying value and the
   difference to the dollars that left the bank is the realized gain or loss (7000). That
   posting is the Balance Paid rule in truemargin.posting.

Unrealized plus realized always equals the dollars paid minus the dollars booked.

Only accounts flagged `revalue` are revalued. A yuan deposit (1210) is not: it is settled in
goods, not cash, so it stays at what it cost.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from truemargin import ledger
from truemargin.ledger import FUNCTIONAL, Entry, Line, Side
from truemargin.money import Money

UNREALIZED = "7010"
REALIZED = "7000"
SOURCE = "FX Revaluation"


@dataclass(frozen=True)
class OpenItem:
    """What is still owed on a revalued account for one PO, and what the books carry it at."""
    account: str
    po_number: str | None
    supplier_code: str | None
    foreign: Money          # yuan still owed
    carrying: Money         # its dollar balance on the books today


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def previous_month_end(d: date) -> date:
    first = d.replace(day=1)
    return month_end(date.fromordinal(first.toordinal() - 1))


def revaluation_key(account: str, on: date) -> str:
    return f"fx:reval:{account}:{on:%Y-%m}"


def revaluation(on: date, items: list[OpenItem], rate: Decimal, rate_date: date, currency: str = "CNY") -> Entry | None:
    """The month-end entry for one revalued account, a pair of lines per PO that moved.

    rate is foreign units per 1 USD (the ECB rate in force on `on`). None if nothing moved.
    """
    if on != month_end(on):
        raise ledger.Invalid(f"{on} is not a month end")
    accounts = {i.account for i in items}
    if len(accounts) > 1:
        raise ledger.Invalid("revalue one account at a time")
    lines: list[Line] = []
    for it in items:
        acct = ledger.ACCOUNTS[it.account]
        if not acct.revalue or acct.currency != currency or it.foreign.currency != currency:
            raise ledger.Invalid(f"{it.account} is not a revalued {currency} account")
        if it.foreign.minor <= 0:
            continue                                     # paid off: nothing left to revalue
        target = ledger.to_functional(it.foreign, rate)
        diff = target.minor - it.carrying.minor          # liability: worth more dollars = a loss
        if acct.normal_side is Side.DEBIT:
            diff = -diff                                 # an asset worth more dollars is a gain
        if diff == 0:
            continue
        usd = Money(abs(diff), FUNCTIONAL)
        dims = {"po_number": it.po_number, "supplier_code": it.supplier_code}
        memo = f"CNY {it.foreign.as_decimal():,} at {rate}: {target} on the books, was {it.carrying}"
        loss = diff > 0
        adjust_side = acct.normal_side if loss else acct.normal_side.other
        lines.append(Line(it.account, adjust_side, Money(0, currency), usd, memo, **dims))
        lines.append(Line(UNREALIZED, adjust_side.other, usd, None,
                          "Unrealized FX loss" if loss else "Unrealized FX gain", **dims))
    if not lines:
        return None
    account = next(iter(accounts))
    entry = Entry(revaluation_key(account, on), on,
                  f"Revalue {account} at {rate} {currency} per USD (ECB {rate_date.isoformat()})", tuple(lines),
                  source=SOURCE, source_ref=f"{account}:{on:%Y-%m}")
    ledger.validate(entry)
    return entry


def carrying_share(carrying: Money, owed: Money, paid: Money) -> Money:
    """The dollar value on the books of the yuan being paid. All of it when the whole balance
    is paid, so no cent is left behind; pro rata, half-even, for a part payment."""
    if paid.minor > owed.minor:
        raise ledger.Invalid(f"paying {paid} against {owed} owed")
    if paid.minor == owed.minor:
        return carrying
    share = (Decimal(carrying.minor) * paid.minor / owed.minor).quantize(Decimal(1), "ROUND_HALF_EVEN")
    return Money(int(share), FUNCTIONAL)
