"""The running example's payables and payees, built from the Day 1 PO fixtures and the day 26
payment fixture. Shared by the payment tests."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from truemargin import purchasing
from truemargin.payments import codec, runs
from truemargin.payments.model import Payable, PayeeAccount

FIX = Path(__file__).resolve().parents[1] / "fixtures"


def example() -> dict:
    return json.loads((FIX / "payments" / "running_example.json").read_text())


def po(number: str) -> purchasing.PurchaseOrder:
    name = {"PO-1042": "po_1042.json", "PO-1043": "po_1043.json"}[number]
    return purchasing.from_json(json.loads((FIX / "example" / name).read_text()))


def people() -> dict[str, str]:
    return example()["people"]


def payables(ex: dict | None = None) -> list[Payable]:
    ex = ex or example()
    out: list[Payable] = []
    for number in ("PO-1042", "PO-1043"):
        p = po(number)
        ev = ex["evidence"][number]
        bl = date.fromisoformat(ev["bl_copy_received"]) if ev["bl_copy_received"] else None
        out += runs.payables_from_po(p, p.supplier_code, bl_copy_received=bl, invoice_number=ev["invoice_number"])
    out += [codec.bill_from_json(b) for b in ex["bills"]]
    return out


def accounts(ex: dict | None = None, *, latest: bool = True) -> dict[str, PayeeAccount]:
    """The current (highest) version per payee, as the repository picks it."""
    ex = ex or example()
    out: dict[str, PayeeAccount] = {}
    for a in ex["accounts"]:
        acct = codec.account_from_json(a, ex["people"])
        if acct.payee_code not in out or acct.version > out[acct.payee_code].version:
            out[acct.payee_code] = acct
    return out


def discrepancies(ex: dict | None = None) -> dict[str, list[tuple[str, str]]]:
    ex = ex or example()
    return {k: [tuple(x) for x in v] for k, v in ex["discrepancies"].items()}
