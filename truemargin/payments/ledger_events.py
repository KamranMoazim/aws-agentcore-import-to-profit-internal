"""What a released payment tells the ledger.

Day 17's posting engine listens on the default bus for source ``truemargin`` and one
detail-type per rule. A paid PO deposit is its "Deposit Paid", a paid PO balance its
"Balance Paid", each keyed by ``detail.event_id`` so posting twice posts once. A paid
vendor bill (Bluewater, Keystone) is its "Supplier Bill Paid": Dr Accounts payable for that
vendor's supplier_code, Cr Cash.
"""
from __future__ import annotations

from datetime import date

from truemargin import posting
from truemargin.money import Money

BILL_SOURCE = posting.SOURCE
BILL_PAID = "Supplier Bill Paid"
PO_RULES = {"deposit": "Deposit Paid", "balance": "Balance Paid"}


def ledger_event(q: dict, paid_on: date, usd_debited_minor: int | None = None) -> dict:
    """One EventBridge entry (source, detail_type, detail) for one released payment request.
    A foreign-currency wire needs the dollars the bank actually debited: the ledger books cash
    at what left the account, never at a rate we guessed."""
    amount = Money(q["amount_minor"], q["currency"])
    base = {"event_id": q["idempotency_key"], "currency": q["currency"], "amount": str(amount.as_decimal()),
            "paid_on": paid_on.isoformat(), "payment_ref": q["item_key"]}
    if q["source_kind"] == "po_instalment":
        po_number, _, part = q["source_ref"].partition("/")
        if part not in PO_RULES:
            raise ValueError(f"{q['source_ref']}: not a deposit or a balance")
        detail = {**base, "po_number": po_number, "supplier_code": q.get("ledger_code") or q["payee_code"]}
        if q["currency"] != posting.FUNCTIONAL:
            if not usd_debited_minor or usd_debited_minor <= 0:
                raise ValueError(f"{q['item_key']}: a {q['currency']} wire needs the USD the bank debited")
            detail["usd_paid"] = str(Money(usd_debited_minor, posting.FUNCTIONAL).as_decimal())
        return {"source": posting.SOURCE, "detail_type": PO_RULES[part], "detail": detail}
    detail = {**base, "payee": q["payee_code"], "supplier_code": q.get("ledger_code") or q["payee_code"],
              "bill_ref": q["source_ref"], "rail": q["rail"], "mercury_request_id": q.get("mercury_request_id")}
    return {"source": BILL_SOURCE, "detail_type": BILL_PAID, "detail": detail}
