"""JSON in and out for payment runs (API bodies, fixtures, Step Functions payloads)."""
from __future__ import annotations

from datetime import date, datetime

from truemargin.money import Money
from truemargin.payments import runs
from truemargin.payments.model import Payable, PayeeAccount, PaymentItem, PaymentRun, Rail


def _dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def _d(v: str | None) -> date | None:
    return date.fromisoformat(v) if v else None


def bill_from_json(d: dict) -> Payable:
    for k in ("payee", "invoice_number", "invoice_date", "due_date", "amount", "currency"):
        if not d.get(k):
            raise ValueError(f"bill is missing {k}")
    return runs.bill_payable(d["payee"], d["invoice_number"], _d(d["invoice_date"]), _d(d["due_date"]),
                             Money.of(d["amount"], d["currency"]), d.get("memo") or d["invoice_number"])


def account_from_json(d: dict, people: dict[str, str] | None = None) -> PayeeAccount:
    people = people or {}
    who = lambda v: people.get(v, v) if v else None  # noqa: E731
    return PayeeAccount(
        payee_code=d["payee"], version=int(d["version"]), rail=Rail(d["rail"]), currency=d["currency"],
        account_last4=d["account_last4"], entered_by=who(d["entered_by"]), entered_at=_dt(d["entered_at"]),
        source=d["source"], bank_name=d.get("bank_name", ""), swift=d.get("swift"),
        routing_last4=d.get("routing_last4"), mercury_recipient_id=d.get("mercury_recipient_id"),
        verified_by=who(d.get("verified_by")), verified_at=_dt(d.get("verified_at")))


def item_to_json(i: PaymentItem) -> dict:
    return {"item_key": i.item_key, "source_kind": i.source_kind.value, "payee": i.payee_code,
            "amount": str(i.amount.as_decimal()), "currency": i.amount.currency,
            "due_date": i.due_date.isoformat() if i.due_date else None, "memo": i.memo,
            "rail": i.rail.value if i.rail else None, "account_version": i.account_version,
            "idempotency_key": i.idempotency_key, "ready": i.ready,
            "holds": [{"code": h.code, "message": h.message} for h in i.holds], "warnings": list(i.warnings)}


def run_to_json(run: PaymentRun) -> dict:
    return {"run_ref": run.run_ref, "run_date": run.run_date.isoformat(),
            "items": [item_to_json(i) for i in run.items],
            "skipped": [{"source_ref": s.source_ref, "reason": s.reason} for s in run.skipped],
            "ready_totals": {c: str(m.as_decimal()) for c, m in sorted(run.totals().items())}}
