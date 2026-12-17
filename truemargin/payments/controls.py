"""The controls on the path to money: who may do what, which states may follow which, what
"cancel" means at each point, and checking what the bank says against what we approved."""
from __future__ import annotations

import re
from decimal import Decimal

from truemargin.money import Money

# ---- who --------------------------------------------------------------------------------------

_AGENTISH = re.compile(r"(agent|runtime|agentcore|bedrock)", re.IGNORECASE)


class NotAllowed(PermissionError):
    pass


def role_name(principal: str) -> str:
    """'arn:aws:sts::1:assumed-role/truemargin-triage-agent/session' -> 'truemargin-triage-agent'."""
    m = re.match(r"^arn:aws[a-z-]*:(?:sts|iam)::\d*:(assumed-role|role|user)/(.+)$", principal)
    if not m:
        return principal
    return m.group(2).split("/")[0] if m.group(1) == "assumed-role" else m.group(2).split("/")[-1]


def is_agent(principal: str) -> bool:
    """Defense in depth. IAM already gives agent roles no route here; this refuses one anyway."""
    return bool(_AGENTISH.search(role_name(principal)))


def require_person(principal: str | None) -> str:
    if not principal:
        raise NotAllowed("no caller identity")
    if is_agent(principal):
        raise NotAllowed(f"{role_name(principal)} looks like an agent; agents never touch payments")
    return principal


def check_approver(prepared_by: str, approver: str) -> None:
    """Dual control: the person who prepared the run cannot approve it.

    Compared on the IAM role or user, not the session name, so one person with two browser
    sessions is still one person.
    """
    require_person(approver)
    if role_name(prepared_by) == role_name(approver):
        raise NotAllowed("the person who prepared this run cannot approve it")


def check_verifier(entered_by: str, verifier: str) -> None:
    require_person(verifier)
    if role_name(entered_by) == role_name(verifier):
        raise NotAllowed("the person who entered new bank details cannot verify them")


# ---- states -----------------------------------------------------------------------------------

REQUEST_TRANSITIONS: dict[str, set[str]] = {
    "prepared": {"approved", "cancelled"},
    "held": {"cancelled"},
    "approved": {"submitted", "instruction_ready", "blocked", "cancelled"},
    "submitted": {"released", "rejected", "cancelled", "cancel_requested"},
    "cancel_requested": {"cancelled", "rejected", "released"},
    "instruction_ready": {"released", "cancelled"},
    "released": set(), "rejected": set(), "cancelled": set(), "blocked": set(),
}
RUN_TRANSITIONS: dict[str, set[str]] = {
    "prepared": {"approved", "cancelled"},
    "approved": {"submitted", "cancelled", "cancel_requested"},
    "submitted": {"closed", "cancel_requested"},
    "cancel_requested": {"closed"},
    "closed": set(), "cancelled": set(),
}
OPEN_REQUEST = {"submitted", "cancel_requested", "instruction_ready"}


def can_move(table: dict[str, set[str]], old: str, new: str) -> bool:
    return new in table.get(old, set())


def cancel_action(status: str) -> str:
    """What cancelling a request means, given where it is.

    cancel_here     nothing has left TrueMargin (or a wire nobody has keyed in yet)
    reject_in_bank  the bank holds a request waiting for release; the controller rejects it there
    too_late        money moved. Getting it back is a second transaction: a recall request
                    through the bank, or a refund or credit from the payee
    nothing         it was never going to be paid, or it is already closed
    """
    if status in ("prepared", "approved", "instruction_ready"):
        return "cancel_here"
    if status in ("submitted", "cancel_requested"):
        return "reject_in_bank"
    if status == "released":
        return "too_late"
    return "nothing"


RECOVERY_STEPS = (
    "Ask the bank to recall the payment today: an ACH can sometimes be reversed within five banking days, "
    "and only for limited reasons such as a duplicate or a wrong amount; a wire recall needs the receiving "
    "bank's and usually the payee's consent",
    "Ask the payee for a refund or a credit against the next invoice, in writing",
    "Record the recovery as its own entries; never edit or delete the original payment",
)

# ---- the bank's view --------------------------------------------------------------------------

MERCURY_STATUS = {"pendingApproval": "submitted", "approved": "released", "rejected": "rejected",
                  "cancelled": "cancelled"}


def status_from_mercury(mercury_status: str) -> str:
    try:
        return MERCURY_STATUS[mercury_status]
    except KeyError:
        raise ValueError(f"unknown Mercury request status {mercury_status!r}") from None


def to_mercury_amount(m: Money) -> Decimal:
    """Mercury's request-send-money takes a USD amount as a JSON number. We send the exact
    decimal text (4152.00), never a float, and refuse anything that is not US dollars."""
    if m.currency != "USD":
        raise ValueError(f"the bank's approval request takes USD only, not {m.currency}")
    if m.minor <= 0:
        raise ValueError("amount must be at least 0.01")
    return m.as_decimal()


def from_mercury_amount(value: Decimal | int | str) -> Money:
    if isinstance(value, float):
        raise TypeError("parse Mercury JSON with parse_float=Decimal")
    return Money.of(Decimal(str(value)), "USD")


def reconcile(expected_amount: Money, expected_recipient: str, expected_method: str, response: dict) -> list[str]:
    """Compare what the bank recorded with what TrueMargin approved: a small positive pay.

    Classic positive pay is the bank checking each cheque against the issuer's list. Here the
    issuer checks the bank: if any of these differ, the request is not the one a person approved.
    """
    problems = []
    got = from_mercury_amount(response["amount"])
    if got != expected_amount:
        problems.append(f"amount: approved {expected_amount}, bank has {got}")
    if response.get("recipientId") != expected_recipient:
        problems.append(f"recipient: approved {expected_recipient}, bank has {response.get('recipientId')}")
    if response.get("paymentMethod") != expected_method:
        problems.append(f"method: approved {expected_method}, bank has {response.get('paymentMethod')}")
    return problems


def recipient_matches(account_last4: str, routing_last4: str | None, recipient: dict) -> list[str]:
    """Before asking the bank to pay a recipient, check the recipient still points where the
    verified version of the bank details says. A recipient edited in the bank after the call-back
    is a bank detail change nobody verified."""
    info = recipient.get("electronicRoutingInfo") or {}
    problems = []
    if recipient.get("status") != "active":
        problems.append(f"recipient status is {recipient.get('status')!r}")
    acct = re.sub(r"\D", "", info.get("accountNumber") or "")
    if acct[-4:] != account_last4:
        problems.append(f"account ends {acct[-4:] or '?'} in the bank, {account_last4} in the verified file")
    if routing_last4 and (info.get("routingNumber") or "")[-4:] != routing_last4:
        problems.append("routing number differs from the verified file")
    return problems
