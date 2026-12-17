"""Payment terms as printed on an invoice, read into the same shape the PO uses.

A factory invoice repeats the payment terms in words: "30% T/T deposit with order, 70% T/T
against copy of B/L". The PO holds the same terms as data (percent in basis points, and the
event that makes each part due). Reading the words back into that shape lets code say whether
the invoice asks to be paid on the terms we agreed, or earlier.

What changes in practice, and why each matters:

* the split moves (30/70 becomes 50/50): more of our money is with the factory before the goods
  are on a ship;
* the balance trigger moves earlier ("against copy of B/L" becomes "before loading"): we pay
  before there is a bill of lading proving the goods were shipped, and lose the only leverage a
  buyer has with an overseas supplier;
* the balance trigger moves later: harmless to us, still worth recording.

The reader is deliberately small. It knows the phrases Chinese exporters actually print for T/T
terms. Anything it cannot read is reported as unreadable, never guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# What makes a payment due, earliest first. The PO's own events (truemargin.purchasing.DueEvent)
# are a subset; "before_loading" exists only because invoices ask for it.
ORDER = ("on_order", "before_loading", "against_bl_copy", "on_arrival", "net_days_after_bl")

# Phrase -> due event. Checked in this order, first match wins.
_DUE_PHRASES: tuple[tuple[str, str], ...] = (
    (r"before (loading|shipment|shipping|delivery)|prior to (loading|shipment)|upon completion of production"
     r"|after inspection,? before", "before_loading"),
    (r"(against|upon|on receipt of|after receiving|on) (the )?(scanned )?cop(y|ies) of (the )?(ocean )?(b/?l|bill of lading)"
     r"|before (the )?release of (the )?original (b/?l|bill of lading)|before telex release"
     r"|against (b/?l|bill of lading) copy", "against_bl_copy"),
    (r"on arrival|after arrival|upon arrival|against arrival notice", "on_arrival"),
    (r"(\d+) days? (after|from) (the )?(b/?l|bill of lading)", "net_days_after_bl"),
    (r"with (the )?order|on order|in advance|advance payment|deposit|upon (order )?confirmation|before production",
     "on_order"),
)


@dataclass(frozen=True)
class Part:
    percent_bp: int
    due: str
    net_days: int | None = None


@dataclass(frozen=True)
class Terms:
    parts: tuple[Part, ...]
    text: str

    @property
    def total_bp(self) -> int:
        return sum(p.percent_bp for p in self.parts)


class Unreadable(ValueError):
    pass


def _due(clause: str) -> tuple[str, int | None]:
    c = clause.lower()
    for pattern, due in _DUE_PHRASES:
        m = re.search(pattern, c)
        if m:
            days = int(m.group(1)) if due == "net_days_after_bl" else None
            return due, days
    raise Unreadable(f"cannot tell when {clause.strip()!r} is due")


def parse(text: str | None) -> Terms:
    """'30% T/T deposit with order, 70% T/T against copy of B/L' -> 3000 on_order + 7000 against_bl_copy.

    Splits on percentages, so 'balance 70% T/T before release of original B/L' works too.
    A 'balance' with no percentage takes whatever is left of 100%.
    """
    if not text or not text.strip():
        raise Unreadable("no payment terms printed")
    t = " ".join(text.split())
    if re.search(r"\b(l/?c|letter of credit|d/?p|d/?a)\b", t, re.I):
        raise Unreadable(f"{t!r} is not T/T; letters of credit and collections are read by a person")
    pieces = [p for p in re.split(r"[,;]|\band\b", t) if p.strip()]
    parts: list[Part] = []
    pending_balance: str | None = None
    for piece in pieces:
        m = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", piece)
        if m:
            bp = int(round(float(m.group(1)) * 100)) if "." in m.group(1) else int(m.group(1)) * 100
            due, days = _due(piece)
            parts.append(Part(bp, due, days))
        elif re.search(r"\bbalance\b", piece, re.I):
            pending_balance = piece
    if pending_balance is not None:
        used = sum(p.percent_bp for p in parts)
        due, days = _due(pending_balance)
        parts.append(Part(10000 - used, due, days))
    if not parts:
        raise Unreadable(f"no percentages in {t!r}")
    terms = Terms(tuple(parts), t)
    if terms.total_bp != 10000:
        raise Unreadable(f"{t!r} adds up to {terms.total_bp / 100:g}%, not 100%")
    return terms


def describe(parts) -> str:
    def one(p) -> str:
        due = p.due.value if hasattr(p.due, "value") else p.due
        pct = f"{p.percent_bp / 100:g}%"
        return f"{pct} {due.replace('_', ' ')}" + (f" ({p.net_days} days)" if p.net_days else "")
    return ", ".join(one(p) for p in parts)


@dataclass(frozen=True)
class Difference:
    message: str
    earlier: bool        # True when the invoice asks for money sooner than the PO


def compare(invoice: Terms, po_terms) -> Difference | None:
    """Compare what the invoice asks for with the PO's terms (purchasing.PaymentTermSpec).

    Returns None when they are the same split with the same triggers. 'Earlier' is judged on
    cumulative money due by each event: if at any event the invoice wants more paid than the
    PO, the invoice is asking for money sooner.
    """
    po_parts = [Part(t.percent_bp, t.due.value if hasattr(t.due, "value") else t.due, t.net_days) for t in po_terms]
    norm = lambda ps: sorted((p.due, p.percent_bp, p.net_days or 0) for p in ps)
    if norm(invoice.parts) == norm(po_parts):
        return None

    def cumulative(ps) -> list[int]:
        return [sum(p.percent_bp for p in ps if ORDER.index(p.due) <= i) for i in range(len(ORDER))]

    inv_c, po_c = cumulative(invoice.parts), cumulative(po_parts)
    earlier = any(a > b for a, b in zip(inv_c, po_c))
    return Difference(f"invoice asks for {describe(invoice.parts)}; the PO says {describe(po_parts)}", earlier)
