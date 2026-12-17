"""Build a payment run: what is owed, what is due, and what must wait.

The builder never drops a problem silently. Every payable it looks at ends up either as a
ready item, a held item with its reasons, or a skipped line that says why (not due yet,
already in another run, the same bill twice). A person approves the run; the holds tell them
what they are not paying and why.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from truemargin.money import Money
from truemargin.payments.model import (Hold, Payable, PayeeAccount, PaymentItem, PaymentRun, Rail, Skipped,
                                       SourceKind)
from truemargin.purchasing import DueEvent, PurchaseOrder

LOOKAHEAD_DAYS = 7               # pay bills due within a week of the run date
RECENT_CHANGE_DAYS = 10          # a verified change this recent still gets a warning on the run
NEAR_DUPLICATE_DAYS = 14         # same payee, same amount, invoices this close: ask a person
RUN_REF = re.compile(r"^PR-\d{4}-\d{2}-\d{2}(-[A-Z0-9]{1,8})?$")


class RunError(ValueError):
    pass


def normalize_invoice_number(number: str) -> str:
    """'KCB 26-4471', 'kcb-26-4471 ' and 'KCB264471' are the same bill."""
    return re.sub(r"[^A-Z0-9]", "", number.upper())


def bill_ref(payee_code: str, invoice_number: str) -> str:
    return f"BILL/{payee_code}/{normalize_invoice_number(invoice_number)}"


def idempotency_key(run_ref: str, item_key: str) -> str:
    """The same run and item always give the same key, so submitting a run twice asks once."""
    return f"truemargin:{run_ref}:{item_key}"


def payables_from_po(po: PurchaseOrder, payee_code: str, *, bl_copy_received: date | None,
                     invoice_number: str | None = None) -> list[Payable]:
    """The PO's instalments as payables. A balance against the B/L copy has no due date
    until the copy is in: the event it waits for has not happened."""
    out = []
    for ins in po.instalments():
        if ins.due == DueEvent.ON_ORDER:
            due_date = po.order_date
        elif ins.due == DueEvent.AGAINST_BL_COPY:
            due_date = bl_copy_received
        elif ins.due == DueEvent.NET_DAYS_AFTER_BL:
            due_date = bl_copy_received + timedelta(days=ins.net_days or 0) if bl_copy_received else None
        else:
            due_date = None
        ref = f"{po.po_number}/{ins.kind}"
        label = f"{po.po_number} {ins.kind} {ins.percent_bp // 100}%"
        # A deposit is paid against the PO (or proforma) before any commercial invoice exists.
        memo = f"{label} ({invoice_number})" if invoice_number and ins.kind != "deposit" else label
        out.append(Payable(SourceKind.PO_INSTALMENT, ref, payee_code, ins.amount, ins.due.value, due_date, memo,
                           invoice_number=invoice_number, po_number=po.po_number, kind=ins.kind))
    return out


def bill_payable(payee_code: str, invoice_number: str, invoice_date: date, due_date: date, amount: Money,
                 memo: str) -> Payable:
    return Payable(SourceKind.BILL, bill_ref(payee_code, invoice_number), payee_code, amount, "date", due_date,
                   memo, invoice_number=invoice_number.strip(), invoice_date=invoice_date, kind="bill")


def _bank_holds(p: Payable, acct: PayeeAccount | None, run_date: date) -> tuple[list[Hold], list[str], Rail | None]:
    if acct is None:
        return [Hold("no_bank_account", f"{p.payee_code} has no bank account on file")], [], None
    holds, warnings = [], []
    age = (run_date - acct.entered_at.date()).days
    if not acct.verified:
        holds.append(Hold("bank_details_unverified",
                          f"{p.payee_code} bank details (version {acct.version}, ending {acct.account_last4}) came "
                          f"from {acct.source} {age} days before this run and nobody has confirmed them by calling "
                          f"a known number; the controller verifies before anything is paid"))
    elif age < RECENT_CHANGE_DAYS and acct.version > 1:
        warnings.append(f"{p.payee_code} bank details changed {age} days ago (verified by {acct.verified_by})")
    if acct.currency != p.amount.currency:
        holds.append(Hold("currency_mismatch",
                          f"the account is in {acct.currency} but {p.source_ref} is owed in {p.amount.currency}"))
    if acct.rail == Rail.ACH:
        if p.amount.currency != "USD":
            holds.append(Hold("ach_is_usd_only", "ACH moves US dollars only"))
        if not acct.mercury_recipient_id:
            holds.append(Hold("no_bank_recipient", f"{p.payee_code} has no recipient in the bank yet"))
    elif acct.rail == Rail.WIRE_INSTRUCTION and not acct.swift:
        holds.append(Hold("no_swift", f"{p.payee_code} has no SWIFT code on file"))
    return holds, warnings, acct.rail


def build_run(run_ref: str, run_date: date, payables: list[Payable], accounts: dict[str, PayeeAccount], *,
              discrepancies: dict[str, list[tuple[str, str]]] | None = None, in_flight: set[str] | None = None,
              include: set[str] | None = None, lookahead_days: int = LOOKAHEAD_DAYS,
              bank_change_open: set[str] | None = None) -> PaymentRun:
    """discrepancies: open document errors per PO number (code, message), e.g. day 3's
    invoiced_vs_packed. in_flight: source refs already in a live request of another run.
    include: refs the preparer asked to pay now even though they are not due by the run's
    horizon. They go into the run, and the checks still decide whether they can be paid.
    bank_change_open (day 25): payees whose supplier has a bank-detail change the controller is
    still checking, from an email or an invoice. Everything to them is held until it is settled."""
    if not RUN_REF.match(run_ref):
        raise RunError(f"run reference {run_ref!r} is not PR-YYYY-MM-DD[-X]")
    discrepancies = discrepancies or {}
    bank_change_open = bank_change_open or set()
    in_flight = in_flight or set()
    include = include or set()
    run = PaymentRun(run_ref, run_date)
    horizon = run_date + timedelta(days=lookahead_days)
    seen: dict[str, Payable] = {}
    for p in sorted(payables, key=lambda x: (x.due_date or date.max, x.source_ref)):
        if p.source_ref in seen:
            first = seen[p.source_ref]
            run.skipped.append(Skipped(p.source_ref, f"duplicate_bill: invoice {p.invoice_number!r} is the same bill "
                                                     f"as {first.invoice_number!r}, already in this run"))
            continue
        if p.source_ref in in_flight:
            run.skipped.append(Skipped(p.source_ref, "already_in_a_run: paid or waiting in an earlier run"))
            continue
        asked = p.source_ref in include
        if p.due_date is None and not asked:
            run.skipped.append(Skipped(p.source_ref, f"waiting: due {p.due.replace('_', ' ').replace('bl', 'B/L')}, which has not happened"))
            continue
        if p.due_date is not None and p.due_date > horizon and not asked:
            run.skipped.append(Skipped(p.source_ref, f"not_due: due {p.due_date.isoformat()}"))
            continue
        seen[p.source_ref] = p
        holds: list[Hold] = []
        early = [f"paid {(p.due_date - run_date).days} days before it is due"] \
            if p.due_date is not None and p.due_date > horizon else []
        if p.amount.minor <= 0:
            holds.append(Hold("nothing_to_pay", f"{p.source_ref} is {p.amount}"))
        if p.due == DueEvent.AGAINST_BL_COPY.value and p.due_date is None:
            holds.append(Hold("awaiting_bl_copy",
                              f"{p.source_ref} is due against a copy of the bill of lading, and no B/L copy is on "
                              f"file. The copy proves the goods were loaded; without it this pays for goods that "
                              f"may still be in the factory"))
        if p.kind == "balance" and p.po_number:
            errs = discrepancies.get(p.po_number, [])
            if errs:
                holds.append(Hold("open_document_discrepancy",
                                  f"{p.po_number} has open document errors ({', '.join(c for c, _ in errs)}): "
                                  + "; ".join(m for _, m in errs)))
        if p.source_kind == SourceKind.BILL:
            for other in seen.values():
                if (other is not p and other.source_kind == SourceKind.BILL and other.payee_code == p.payee_code
                        and other.amount == p.amount and other.invoice_date and p.invoice_date
                        and abs((other.invoice_date - p.invoice_date).days) <= NEAR_DUPLICATE_DAYS):
                    holds.append(Hold("possible_duplicate",
                                      f"{p.invoice_number} has the same amount ({p.amount}) as {other.invoice_number} "
                                      f"from {p.payee_code} within {NEAR_DUPLICATE_DAYS} days"))
        if p.payee_code in bank_change_open:
            holds.append(Hold("bank_change_reported",
                              f"{p.payee_code} has a bank-detail change the controller is still checking by calling "
                              f"the number on file; nothing is paid to them until it is settled"))
        bank_holds, warnings, rail = _bank_holds(p, accounts.get(p.payee_code), run_date)
        holds += bank_holds
        warnings = early + warnings
        acct = accounts.get(p.payee_code)
        run.items.append(PaymentItem(
            item_key=p.source_ref, source_kind=p.source_kind, payee_code=p.payee_code, amount=p.amount,
            due_date=p.due_date, memo=p.memo, rail=rail, account_version=acct.version if acct else None,
            idempotency_key=idempotency_key(run_ref, p.source_ref), holds=tuple(holds), warnings=tuple(warnings)))
    return run


def suggested_short_pay(balance: Money, unit_price: Money, units_short: int) -> Money:
    """What the balance would be if the units not packed are not paid for. A suggestion for
    the AP clerk, never applied by the builder: short-paying is a decision with the supplier."""
    return balance - unit_price.times(units_short)
