"""Day 24: who decides an agent's proposal, and what their decision may change.

    proposal (agent) ──> approval for the owner's role ──approve / edit / reject──> done
                                      │
                                      └─escalate──> approval for the controller ──> done

Rules, all checked here before anything is written:

  * the owner's role decides, unless the controller has to: the type is the controller's, or the
    money at risk is 2,500.00 USD or more, or there is money at risk that can't be put in dollars
  * a person decides; whoever asked for this approval cannot decide it (the escalating clerk,
    say); the controller can decide anything that waits on any role
  * approve takes the proposal as it is, plus the fields only a person can fill in (the debit
    note's number); anything else changed is an edit, recorded with both values
  * an edit stays inside what the type allows, and a non-controller can't edit an amount past
    their own limit (they escalate instead)
  * reject and escalate need a note saying why

The limit was module 5's pick and Kamran confirmed it on 18 Dec 2026: PLAN.md says the AP clerk
approves "within limits" and the controller approves over-limit exceptions, without a number. It sits next to the decision
rights' 1,000.00 USD fleet cap: the system settles less than a clerk, and a clerk less than the controller.
"""
from __future__ import annotations

from dataclasses import dataclass

from truemargin.exceptions import taxonomy
from truemargin.triage import tools

APPROVER_LIMIT_USD_MINOR = 250_000          # strictly under, for every role but the controller
DECISIONS = ("approve", "edit", "reject", "escalate")
RECORD_KIND = {"approve": "approval", "edit": "edited_approval", "reject": "rejection", "escalate": "escalation"}
STATUS = {"approve": "approved", "edit": "edited", "reject": "rejected", "escalate": "escalated"}
SYSTEM_ACTOR = "system:approvals"


class Refused(Exception):
    """The decision is not allowed. kind: 'forbidden' (not this person), 'state', or 'invalid'."""

    def __init__(self, message: str, kind: str = "invalid"):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Route:
    role: str
    reason: str


def usd(minor: int) -> str:
    return f"{minor // 100:,}.{minor % 100:02d} USD"


def required_role(exception_type: str, amount_usd_minor: int | None, money_not_in_usd: bool = False) -> Route:
    """Which role decides a proposal on this type of exception, with the money at risk in US cents."""
    t = taxonomy.get(exception_type)
    if t.owner == "controller":
        return Route("controller", f"{t.code} belongs to the controller")
    if money_not_in_usd:
        return Route("controller", "the money at risk has no US dollar figure, so the controller decides")
    if amount_usd_minor is not None and amount_usd_minor >= APPROVER_LIMIT_USD_MINOR:
        return Route("controller", f"{usd(amount_usd_minor)} is not under the {usd(APPROVER_LIMIT_USD_MINOR)} "
                                   f"limit for the {t.owner.replace('_', ' ')}")
    at_risk = f"{usd(amount_usd_minor)} at risk, under" if amount_usd_minor is not None else "no money at risk, inside"
    return Route(t.owner, f"{at_risk} the {usd(APPROVER_LIMIT_USD_MINOR)} limit: the owner decides")


def may_decide(*, actor_id: str, actor_kind: str, roles: tuple[str, ...], required: str, requested_by: str) -> None:
    """Raise Refused unless this person may decide an approval waiting on `required`."""
    if actor_kind != "person" or not actor_id.startswith("user:"):
        raise Refused("only a person decides an approval", "forbidden")
    if actor_id == requested_by:
        raise Refused("you asked for this approval, so someone else decides it", "forbidden")
    if "controller" not in roles and required not in roles:
        raise Refused(f"this approval waits on the {required.replace('_', ' ')}", "forbidden")


@dataclass(frozen=True)
class Outcome:
    resolution: str
    details: dict
    changed: tuple[str, ...]        # empty unless it is an edit


def _amount_ok(details: dict) -> None:
    if "amount_minor" in details:
        v = details["amount_minor"]
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise Refused("amount_minor is a whole number of minor units, zero or more")


def changed_fields(proposed: dict, approved: dict, fill_in: tuple[str, ...]) -> tuple[str, ...]:
    """What an approver changed, as 'resolution' and 'details.<field>'. Filling in a field the proposal
    left empty for a person is not a change."""
    out = []
    if proposed["resolution"] != approved["resolution"]:
        out.append("resolution")
    p, a = proposed["details"], approved["details"]
    for k in sorted(set(p) | set(a)):
        if k in fill_in and p.get(k) in (None, "") and k in a:
            continue
        if p.get(k) != a.get(k):
            out.append(f"details.{k}")
    return tuple(out)


def outcome(*, decision: str, exception_type: str, proposal: dict, fills: dict | None = None,
            resolution: str | None = None, details: dict | None = None, note: str = "") -> Outcome | None:
    """Check a decision's content against the proposal. Returns what gets recorded for approve and
    edit, None for reject and escalate. `proposal` is the proposal record's body."""
    if decision not in DECISIONS:
        raise Refused(f"decide one of {', '.join(DECISIONS)}")
    if decision in ("reject", "escalate"):
        if len(note.strip()) < 10:
            raise Refused(f"{decision} needs a note saying why, for the record")
        return None
    t = taxonomy.get(exception_type)
    fill_in = tuple(proposal.get("leftForApprover") or ())
    fills = dict(fills or {})
    proposed = {"resolution": proposal["resolution"], "details": dict(proposal.get("details") or {})}
    if decision == "approve":
        extra = sorted(k for k in fills if k not in fill_in)
        if extra:
            raise Refused(f"approve fills in only {', '.join(fill_in) or 'nothing'}; "
                          f"changing {', '.join(extra)} is an edit")
        approved = {"resolution": proposed["resolution"], "details": {**proposed["details"], **fills}}
    else:
        if not resolution or details is None:
            raise Refused("an edit says the resolution and every detail it approves")
        approved = {"resolution": resolution, "details": {**dict(details), **fills}}
    res, det = approved["resolution"], approved["details"]
    if res in tools.NOT_PROPOSABLE or res not in t.resolutions:
        raise Refused(f"{t.code} cannot be closed as {res} here; allowed: "
                      f"{', '.join(r for r in t.resolutions if r not in tools.NOT_PROPOSABLE)}")
    missing = taxonomy.missing_fields(res, det)
    if missing:
        raise Refused(f"{res} needs {', '.join(missing)} before it can be approved")
    _amount_ok(det)
    changes = changed_fields(proposed, approved, fill_in)
    if decision == "edit" and not changes:
        raise Refused("nothing changed; approve it instead")
    if decision == "edit" and len(note.strip()) < 10:
        raise Refused("an edit needs a note saying why it differs from the proposal")
    return Outcome(res, det, changes)


def edit_within_limit(roles: tuple[str, ...], approved_usd_minor: int | None) -> None:
    """A non-controller can't approve an amount, edited or not, at or over their limit."""
    if "controller" in roles or approved_usd_minor is None:
        return
    if approved_usd_minor >= APPROVER_LIMIT_USD_MINOR:
        raise Refused(f"{usd(approved_usd_minor)} is over your {usd(APPROVER_LIMIT_USD_MINOR)} limit; "
                      "escalate it to the controller", "forbidden")


def can_escalate(required: str) -> None:
    if required == "controller":
        raise Refused("it already waits on the controller; there is no one above to hand it to", "state")


# ---- what happens on approve --------------------------------------------------------------------

ON_APPROVE = {
    "debit_note": "TrueMargin records debit note {debit_note_ref} for {amount} against the supplier, and "
                  "the credit comes off what is owed to them.",
    "accepted_variance": "The {amount} difference is accepted: the bill stands as it is and the variance "
                         "is booked, not disputed.",
    "supplier_reissued": "The document is replaced by the supplier's reissued {document_ref}; the old one "
                         "is kept and marked superseded.",
    "po_amended": "PO {po_number} is amended to the agreed terms, and the match runs again against it.",
    "corrected_value": "{field} is set to {value}, as confirmed against the page.",
    "accrual_trued_up": "The accrual is trued up by journal {journal_ref}.",
    "duty_corrected": "The duty is corrected on entry {entry_number}.",
    "mapping_confirmed": "The supplier's item is mapped to {sku} for this and every later document.",
}
NOT_PAYMENT = ("Nothing is paid: a payment run is approved separately, and a second person releases it "
               "in Mercury.")


def what_happens(resolution: str, details: dict, currency: str | None, exception_type: str) -> str:
    """One plain paragraph: what approving this does, and what it does not do."""
    amount = details.get("amount_minor")
    cur = details.get("currency") or currency or ""
    vals = {k: (v if v not in (None, "") else f"[{k.replace('_', ' ')}, filled in when you approve]")
            for k, v in details.items()}
    vals["amount"] = f"{amount / 100:,.2f} {cur}".strip() if isinstance(amount, int) else "the difference"
    template = ON_APPROVE.get(resolution)
    if template:
        class _Missing(dict):
            def __missing__(self, k):
                return f"[{k.replace('_', ' ')}, filled in when you approve]"
        first = template.format_map(_Missing(vals))
    else:
        first = f"The exception closes as {resolution.replace('_', ' ')}."
    t = taxonomy.get(exception_type)
    return f"{first} The exception closes: {t.resolved_means} {NOT_PAYMENT}"
