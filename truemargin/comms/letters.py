"""The three letters the comms agent drafts, and the checks every draft passes before a person sees it.

A letter is built on facts the database holds (the PO, the invoice, the debit note's number and
amount, the units short, the dates). The agent writes the words around them. The checks make the
words safe to put in front of a person:

* every reference and amount in the facts appears in each language version, exactly;
* no number appears that is not in the facts (an invented quantity or date is the usual mistake);
* no bank detail, payment promise, link or email address: a letter about a debit note never says
  where or when money moves, and a reply address in the body is a second recipient nobody chose;
* a Chinese supplier gets English and Chinese, both checked the same way. The English is the
  version of record; the Chinese is a courtesy the person can read the numbers of, not the words.

The recipient is not part of a draft. It comes from the supplier master when the person sends.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal

from truemargin.money import Money

MAX_SUBJECT = 150
MAX_BODY = 4000
# Where the supplier writes in Chinese, the letter goes in both languages.
CHINESE_COUNTRIES = ("CN",)


@dataclass(frozen=True)
class Kind:
    code: str
    title: str
    exception_types: tuple[str, ...]
    required: tuple[str, ...]          # facts the letter can't be written without
    anchors: tuple[str, ...]           # facts that must appear verbatim in every language version
    contact_role: str                  # which supplier contact gets it
    asks: str                          # what the letter asks the supplier to do, for the agent


KINDS: dict[str, Kind] = {k.code: k for k in (
    Kind("debit_note", "Debit note",
         ("match.quantity_short", "match.price", "match.billed_over_order", "invoice_vs_packing_list",
          "receiving_short_in_transit", "receiving_damaged"),
         ("po_number", "invoice_number", "debit_note_ref", "amount", "reason"),
         ("po_number", "invoice_number", "debit_note_ref", "amount"),
         "accounts",
         "Tell the supplier we have raised the debit note against their invoice, for the amount and the reason "
         "given, and ask them to acknowledge it and confirm it in their own records. Do not say when or how "
         "any payment is made."),
    Kind("short_ship_claim", "Short-shipment claim",
         ("receiving_short_in_transit", "match.quantity_short", "invoice_vs_packing_list"),
         ("po_number", "invoice_number", "lines"),
         ("po_number", "invoice_number"),
         "sales",
         "List each item that was invoiced but not received, with the units invoiced, received and short, and "
         "ask the supplier whether they will ship the missing units or issue a credit note. Ask them to check "
         "their loading records for the container."),
    Kind("delay_inquiry", "Delay inquiry",
         ("shipment_delayed", "milestone_overdue"),
         ("po_number", "shipment_ref", "planned", "latest"),
         ("po_number", "shipment_ref"),
         "logistics",
         "Say the shipment is later than planned, with the planned and latest dates, and ask the supplier for "
         "the reason and the date they now expect. Ask whether any other open order is affected."),
)}


class LetterError(ValueError):
    pass


def language_for(country: str) -> str:
    return "en+zh" if (country or "").upper() in CHINESE_COUNTRIES else "en"


def kinds_for(exception_type: str) -> list[str]:
    return [k.code for k in KINDS.values() if exception_type in k.exception_types]


def get(kind: str) -> Kind:
    if kind not in KINDS:
        raise LetterError(f"unknown letter {kind!r}; known: {', '.join(KINDS)}")
    return KINDS[kind]


def money_text(m: Money) -> str:
    """'1,250.00 USD': the one way an amount is written in a letter, in both languages."""
    return str(m)


def facts_hash(facts: dict) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()


def missing_facts(kind: str, facts: dict) -> list[str]:
    return [f for f in get(kind).required if facts.get(f) in (None, "", [], {})]


# ---- what a draft may and may not contain -------------------------------------------------------

_NUMBER = re.compile(r"(?<![A-Za-z0-9])\d[\d,]*(?:\.\d+)?")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_URL = re.compile(r"(https?://|www\.)\S+", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
FORBIDDEN = (
    ("bank_details", re.compile(r"\b(bank|iban|swift|bic|beneficiary|routing|account\s+(number|no\.?|details))\b",
                                re.I)),
    ("bank_details", re.compile(r"银行|账户|账号|户名|收款人|汇款")),
    ("payment_promise", re.compile(r"\b(we\s+will\s+(pay|remit|transfer|wire|release)|payment\s+will\s+be|"
                                   r"deduct(ed)?\s+from\s+(the\s+)?(next\s+|balance\s+)?payment|wire\s+transfer)\b",
                                   re.I)),
    ("payment_promise", re.compile(r"(我们|我方)(将|会).{0,4}(付款|支付|汇)|从.{0,6}(货款|付款)中扣")),
)


def _plain_number(text: str) -> str:
    """'1,250.00' -> '1250', '0.50' -> '0.5', '07' -> '7': one spelling per value."""
    raw = text.replace(",", "")
    try:
        d = Decimal(raw)
    except Exception:
        return raw
    return format(d.normalize(), "f") if d != d.to_integral() else str(int(d))


def numbers_in(text: str) -> set[str]:
    return {_plain_number(n) for n in _NUMBER.findall(text or "")}


def _fact_strings(value) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _fact_strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _fact_strings(v)]
    return [str(value)]


def allowed_numbers(facts: dict) -> set[str]:
    """Every number the facts spell, and the parts of their dates and references."""
    out: set[str] = set()
    for s in _fact_strings(facts):
        out |= numbers_in(s)
        out |= numbers_in(re.sub(r"[-/:T]", " ", s))
    return out


def anchor_texts(kind: str, facts: dict) -> list[str]:
    """The exact strings each language version has to carry."""
    out = []
    for name in get(kind).anchors:
        v = facts.get(name)
        if v not in (None, ""):
            out.append(str(v))
    for line in facts.get("lines") or []:
        if line.get("item_code"):
            out.append(str(line["item_code"]))
    return out


@dataclass(frozen=True)
class Draft:
    subject_en: str
    body_en: str
    subject_zh: str = ""
    body_zh: str = ""

    def versions(self) -> list[tuple[str, str, str]]:
        out = [("en", self.subject_en, self.body_en)]
        if self.subject_zh or self.body_zh:
            out.append(("zh", self.subject_zh, self.body_zh))
        return out


def check(kind: str, facts: dict, language: str, draft: Draft, *, strict_numbers: bool = True) -> list[str]:
    """Problems with a draft, as sentences the agent (or a person editing it) can act on. Empty is fine.
    strict_numbers=False is for a person's edit: they may add a number the facts don't hold (a date
    they agreed on the phone); everything else is checked the same."""
    get(kind)
    problems: list[str] = []
    if language == "en+zh" and not (draft.subject_zh.strip() and draft.body_zh.strip()):
        problems.append("this supplier gets the letter in English and Chinese; the Chinese version is missing")
    if language == "en" and (draft.subject_zh or draft.body_zh):
        problems.append("this supplier gets the letter in English only")
    allowed = allowed_numbers(facts)
    anchors = anchor_texts(kind, facts)
    for lang, subject, body in draft.versions():
        if not subject.strip() or not body.strip():
            problems.append(f"{lang}: subject and body are both needed")
            continue
        if len(subject) > MAX_SUBJECT or "\n" in subject:
            problems.append(f"{lang}: the subject is one line of at most {MAX_SUBJECT} characters")
        if len(body) > MAX_BODY:
            problems.append(f"{lang}: the body is longer than {MAX_BODY} characters")
        if lang == "zh" and not _CJK.search(body):
            problems.append("zh: the Chinese body has no Chinese in it")
        if lang == "en" and _CJK.search(subject + body):
            problems.append("en: the English version has Chinese in it; put it in the Chinese version")
        text = f"{subject}\n{body}"
        for a in anchors:
            if a not in text:
                problems.append(f"{lang}: {a!r} must appear exactly as written")
        extra = sorted(numbers_in(text) - allowed, key=lambda n: (len(n), n))
        if extra and strict_numbers:
            problems.append(f"{lang}: numbers not in the facts: {', '.join(extra[:8])}")
        if _URL.search(text):
            problems.append(f"{lang}: no links")
        if _EMAIL.search(text):
            problems.append(f"{lang}: no email addresses; the recipient comes from the supplier master")
        if _IBAN.search(text):
            problems.append(f"{lang}: no bank details")
        for code, pattern in FORBIDDEN:
            if pattern.search(text) and f"{lang}: {code.replace('_', ' ')}" not in " ".join(problems):
                problems.append(f"{lang}: {code.replace('_', ' ')}: a letter never says where or when money moves")
    return problems


# ---- facts from an exception --------------------------------------------------------------------

def debit_amount(facts: dict) -> Money | None:
    if facts.get("amount_minor") is None or not facts.get("currency"):
        return None
    return Money(int(facts["amount_minor"]), str(facts["currency"]).strip())


def build_facts(kind: str, exception: dict, supplier: dict, decided: dict, extra: dict) -> dict:
    """The facts for one letter, from the exception row, the supplier, the person's decision on it
    (day 24's approval details or the resolve event: debit_note_ref, amount_minor, currency) and what
    the repo read for the kind (invoice number, short lines, planned and latest dates)."""
    k = get(kind)
    if exception["type"] not in k.exception_types:
        raise LetterError(f"a {k.title.lower()} is not written for {exception['type']}")
    facts: dict = {
        "exception_id": exception["id"],
        "supplier_code": supplier["code"],
        "supplier_name": supplier["name"],
        "po_number": exception.get("po_number") or extra.get("po_number"),
        "invoice_number": extra.get("invoice_number"),
    }
    if kind == "debit_note":
        if decided.get("debit_note_ref"):
            facts["debit_note_ref"] = decided["debit_note_ref"]
        amt = debit_amount(decided)
        if amt is not None:
            facts["amount"] = money_text(amt)
            facts["amount_minor"], facts["currency"] = amt.minor, amt.currency
        facts["reason"] = exception.get("title")
        if extra.get("lines"):
            facts["lines"] = extra["lines"]
    elif kind == "short_ship_claim":
        facts["lines"] = extra.get("lines") or []
    else:
        facts["shipment_ref"] = exception.get("shipment_ref") or extra.get("shipment_ref")
        facts["planned"] = extra.get("planned")
        facts["latest"] = extra.get("latest")
    if facts.get("amount_minor") == 0:
        raise LetterError("a debit note for nothing is not a letter")
    return {k2: v for k2, v in facts.items() if v not in (None, "")}
