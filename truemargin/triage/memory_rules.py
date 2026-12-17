"""What the triage agent may keep in AgentCore Memory, and how it forgets.

Facts live in the database: amounts, quantities, prices, bank details, people's contact details,
what was decided. Memory keeps only working context about a supplier that helps the next triage
start in the right place ("their packing lists often count cartons, not units"). Five rules:

  1. A note that carries a fact the database owns is refused before it is written: money, long
     numbers (accounts, phones, quantities in the thousands), email addresses, links, bank words.
  2. Notes are short (280 characters) and in the agent's own words.
  3. Raw conversation events expire after 30 days; extracted records after 90.
  4. Notes are kept per supplier, under one namespace, so one supplier can be forgotten whole.
  5. A note is a lead, never evidence: the agent checks it with a read tool before relying on it,
     and `propose_resolution` refuses memory refs.
"""
from __future__ import annotations

import re

NOTE_MAX = 280
EVENT_EXPIRY_DAYS = 30
RECORD_EXPIRY_DAYS = 90
STRATEGY_NAME = "supplier_working_context"
NAMESPACE_TEMPLATE = "/suppliers/{actorId}/working-context"

_SUPPLIER = re.compile(r"^[A-Z0-9]{3,10}$")
_REFUSALS = (
    (re.compile(r"(?i)(\$|€|£|¥|\b(?:usd|eur|gbp|cny|rmb|hkd)\b)\s*\d|\d[\d,.]*\s*(?:usd|eur|gbp|cny|rmb|yuan|dollars?)\b"),
     "money"),
    (re.compile(r"\d[\d ,.\-]{4,}\d"), "a long number"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "an email address"),
    (re.compile(r"(?i)https?://|www\."), "a link"),
    (re.compile(r"(?i)\b(iban|swift|bic|routing|account (?:number|no)|bank (?:account|details)|sort code|password)\b"),
     "bank or account details"),
)


def actor_id(supplier_code: str) -> str:
    if not _SUPPLIER.match(supplier_code or ""):
        raise ValueError(f"{supplier_code!r} is not a supplier code")
    return f"supplier-{supplier_code}"


def namespace(supplier_code: str) -> str:
    return NAMESPACE_TEMPLATE.replace("{actorId}", actor_id(supplier_code))


def refusals(note: str) -> list[str]:
    """Why a note may not be kept; empty when it may."""
    out = []
    if not note or not note.strip():
        return ["empty"]
    if len(note) > NOTE_MAX:
        out.append(f"longer than {NOTE_MAX} characters")
    out += [why for rx, why in _REFUSALS if rx.search(note)]
    return out


def keepable(notes: list[str]) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split proposed notes into the ones memory may keep and the refused ones with reasons."""
    kept, refused = [], []
    for n in notes:
        why = refusals(n)
        (refused.append((n, why)) if why else kept.append(n.strip()))
    return kept, refused


def recall_preface(records: list[str]) -> str:
    """Retrieved notes, framed so the model treats them as leads."""
    if not records:
        return "Working notes about this supplier: none."
    lines = "\n".join(f"- {r}" for r in records[:8])
    return ("Working notes about this supplier from earlier triage. They are leads, not evidence: check "
            "anything you rely on with a read tool, and never cite a note in a proposal.\n" + lines)


def forget_supplier(client, memory_id: str, supplier_code: str) -> int:
    """Delete every extracted record kept for one supplier (offboarded, or asked to forget).

    `client` is a boto3 'bedrock-agentcore' client. Returns how many records were deleted. Raw events
    are not listed per record; they expire on their own after EVENT_EXPIRY_DAYS.
    """
    ns, deleted, token = namespace(supplier_code), 0, None
    while True:
        kw = {"memoryId": memory_id, "namespace": ns, "maxResults": 100}
        if token:
            kw["nextToken"] = token
        page = client.list_memory_records(**kw)
        for r in page.get("memoryRecordSummaries", []):
            client.delete_memory_record(memoryId=memory_id, memoryRecordId=r["memoryRecordId"])
            deleted += 1
        token = page.get("nextToken")
        if not token:
            return deleted
