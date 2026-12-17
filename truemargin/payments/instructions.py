"""A factory wire as a prepared instruction: everything a person needs to key it in at the
bank, nothing they could not check against the verified supplier file.

TrueMargin never holds the full account number. The instruction shows the last four digits;
the person keying the wire takes the full number from the bank's saved beneficiary, which was
set up after a call-back, and checks the last four match.
"""
from __future__ import annotations

import textwrap

from truemargin.payments.model import PayeeAccount, PaymentItem, Rail

LINE = 35          # SWIFT MT103 field 70 (remittance information): 4 lines of 35 characters
LINES = 4


def remittance_lines(text: str) -> list[str]:
    lines = textwrap.wrap(" ".join(text.split()), LINE)
    if len(lines) > LINES:
        raise ValueError(f"remittance text needs {len(lines)} lines; a wire carries {LINES} of {LINE} characters")
    return lines


def wire_instruction(item: PaymentItem, account: PayeeAccount, beneficiary_name: str, *,
                     ordering_customer: str = "Oakline Home Co.") -> dict:
    if item.rail != Rail.WIRE_INSTRUCTION or not item.ready:
        raise ValueError(f"{item.item_key} is not a ready wire")
    if account.version != item.account_version:
        raise ValueError(f"{item.item_key} was approved against bank details version {item.account_version}, "
                         f"not {account.version}")
    remittance = remittance_lines(f"{item.memo} {item.item_key}")
    return {
        "item_key": item.item_key,
        "amount": str(item.amount.as_decimal()),
        "currency": item.amount.currency,
        "ordering_customer": ordering_customer,
        "beneficiary": beneficiary_name,
        "beneficiary_bank": account.bank_name,
        "swift": account.swift,
        "account_ending": account.account_last4,
        "bank_details_version": account.version,
        "charges": "OUR",          # we pay all fees, so the factory receives the full invoice amount
        "remittance": remittance,
        "purpose": "Payment for goods (trade in goods), " + item.amount.currency,
        "checks": [
            f"Beneficiary account in the bank's saved template ends {account.account_last4}",
            f"SWIFT is {account.swift}",
            f"Amount and currency are {item.amount}",
            "Charges OUR, so intermediary fees do not short the supplier",
        ],
    }
