"""Day 21: what can happen to an exception, who may do it, and what the inbox shows.

    open ──wait──> waiting ──resume──> open
     │
     ├──propose (agent, day 22)──> proposed ──send_for_approval──> awaiting_approval
     │                                 └──withdraw──> open             │
     ├──resolve──> resolved <─────────────────approve (day 24)─────────┘
     ├──auto_resolve (system:decision-rights only, day 23)──> resolved
     ├──dismiss──> dismissed                         reject ──> open
     └──reassign / comment (any open state)
    resolved | dismissed ──reopen (controller)──> open

Rules that hold for every type:
  * only the owner role or the controller acts on an exception; anyone signed in may comment
  * agents may only propose; they never resolve, dismiss, approve or reassign
  * only system:decision-rights settles without a person, and only as accepted_variance (day 23)
  * a resolution must be one the type allows, with the fields that resolution needs
  * only the controller reassigns and reopens
  * while an exception is `waiting` (on a supplier, a forwarder, a broker) its SLA clock stops

The functions here are pure: they take the current row and an event and return the new row
fields and the event to append, or raise Refused. The repository applies them under a row lock.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from truemargin.exceptions import aging, taxonomy

STATUSES = ("open", "waiting", "proposed", "awaiting_approval", "resolved", "dismissed")
OPEN_STATUSES = ("open", "waiting", "proposed", "awaiting_approval")
CLOSED = ("resolved", "dismissed")
DISMISSALS = ("duplicate", "no_action_needed")

# action -> statuses it may start from
FROM = {
    "comment": OPEN_STATUSES + CLOSED,
    "wait": ("open",),
    "resume": ("waiting",),
    "propose": ("open",),
    "withdraw": ("proposed",),
    "send_for_approval": ("proposed",),
    "approve": ("awaiting_approval",),
    "reject": ("awaiting_approval",),
    "resolve": ("open", "proposed"),
    "auto_resolve": ("open", "proposed"),
    "dismiss": ("open", "proposed"),
    "reassign": OPEN_STATUSES,
    "reopen": CLOSED,
}
TO = {"wait": "waiting", "resume": "open", "propose": "proposed", "withdraw": "open",
      "send_for_approval": "awaiting_approval", "approve": "resolved", "reject": "open",
      "resolve": "resolved", "auto_resolve": "resolved", "dismiss": "dismissed", "reopen": "open"}

AGENT_ACTIONS = ("propose", "comment")
# The approval workflow (day 24) records approvals and rejections for the person who made them,
# after checking that person's limits; nobody approves through the plain inbox API.
SYSTEM_ACTIONS = ("send_for_approval", "withdraw", "approve", "reject")
CONTROLLER_ONLY = ("reassign", "reopen")
# Day 23: only the decision-rights check settles an exception without a person, and only as an
# accepted variance inside the limits (truemargin/triage/decision_rights.py checks those first).
AUTO_ACTIONS = ("auto_resolve",)
DECISION_RIGHTS = "system:decision-rights"


class Refused(Exception):
    """The event is not allowed. The message says why, in words for the person who tried.

    kind: 'state' (not from this status), 'forbidden' (not this actor), 'invalid' (missing or wrong fields).
    """

    def __init__(self, message: str, kind: str = "invalid"):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Actor:
    id: str                  # cognito sub, or "agent:triage", or "system:approvals"
    kind: str                # person | agent | system
    roles: tuple[str, ...] = ()

    @property
    def is_controller(self) -> bool:
        return "controller" in self.roles


@dataclass(frozen=True)
class Event:
    action: str
    note: str = ""
    resolution: str = ""
    details: dict = field(default_factory=dict)
    owner_role: str = ""      # for reassign
    waiting_on: str = ""      # for wait: supplier | forwarder | broker | customer | internal


def check(row: dict, ev: Event, actor: Actor) -> None:
    """Raise Refused unless `actor` may apply `ev` to the exception `row`."""
    status = row["status"]
    if ev.action not in FROM:
        raise Refused(f"unknown action {ev.action!r}")
    if status not in FROM[ev.action]:
        raise Refused(f"cannot {ev.action} an exception that is {status}", "state")
    if ev.action in AUTO_ACTIONS or actor.id == DECISION_RIGHTS:
        if actor.kind != "system" or actor.id != DECISION_RIGHTS or ev.action not in AUTO_ACTIONS:
            raise Refused("only the decision-rights check settles an exception without a person", "forbidden")
        if ev.resolution != "accepted_variance" or ev.resolution not in taxonomy.get(row["type"]).resolutions:
            raise Refused("the system settles only as accepted_variance, on a type that allows it")
        missing = taxonomy.missing_fields(ev.resolution, ev.details)
        if missing:
            raise Refused(f"{ev.resolution} needs {', '.join(missing)}")
        if not ev.note:
            raise Refused("auto_resolve needs a note saying which limit it is inside")
        return
    if actor.kind == "agent":
        if ev.action not in AGENT_ACTIONS:
            raise Refused(f"agents may only propose; {ev.action} needs a person", "forbidden")
        return
    if ev.action in SYSTEM_ACTIONS and actor.kind != "system":
        raise Refused(f"{ev.action} is done by the approval workflow", "forbidden")
    if actor.kind == "system":
        if ev.action not in SYSTEM_ACTIONS + ("comment",):
            raise Refused(f"the system may not {ev.action}", "forbidden")
        return
    if ev.action == "comment":
        return
    if ev.action in CONTROLLER_ONLY and not actor.is_controller:
        raise Refused(f"only the controller may {ev.action}", "forbidden")
    if not actor.is_controller and row["owner_role"] not in actor.roles:
        raise Refused(f"this exception belongs to {row['owner_role']}", "forbidden")
    t = taxonomy.get(row["type"])
    if ev.action in ("resolve", "dismiss"):
        if not ev.resolution:
            raise Refused("say how it was resolved")
        if ev.resolution not in t.resolutions:
            raise Refused(f"{t.code} cannot be closed as {ev.resolution}; allowed: {', '.join(t.resolutions)}")
        if (ev.action == "dismiss") != (ev.resolution in DISMISSALS):
            raise Refused(f"{ev.resolution} is {'a dismissal' if ev.resolution in DISMISSALS else 'not a dismissal'}")
        missing = taxonomy.missing_fields(ev.resolution, ev.details)
        if missing:
            raise Refused(f"{ev.resolution} needs {', '.join(missing)}")
        if t.code == "vendor_bank_change" and ev.resolution == "verified_by_callback":
            # the call-back is the control: the number dialled must be the one on file before the change
            if ev.details.get("called_number_source") != "vendor_master":
                raise Refused("call back on the number in the vendor master, never one in the email")
    if ev.action == "wait" and not ev.waiting_on:
        raise Refused("say who it is waiting on")
    if ev.action == "reassign" and ev.owner_role not in taxonomy.ROLES:
        raise Refused(f"owner must be one of {', '.join(taxonomy.ROLES)}")
    if ev.action in ("resolve", "dismiss", "reopen", "wait", "resume", "reassign") and not ev.note \
            and ev.action != "resume":
        raise Refused(f"{ev.action} needs a note saying why")


def apply(row: dict, ev: Event, actor: Actor, now: datetime) -> dict:
    """The row fields that change. Call `check` first."""
    out: dict = {}
    if ev.action in TO:
        out["status"] = TO[ev.action]
    if ev.action == "wait":
        out["waiting_on"] = ev.waiting_on
        out["waiting_since"] = now
    if ev.action == "resume":
        paused = aging.business_seconds(row["waiting_since"], now)
        out["due_at"] = aging.add_business_seconds(due_of(row), paused)
        out["waiting_on"] = None
        out["waiting_since"] = None
    if ev.action in ("resolve", "dismiss", "approve", "auto_resolve"):
        out["resolved_at"] = now
        out["resolution"] = ev.resolution or row.get("resolution")
        # the approval workflow records an approval for the person who made it (day 24)
        out["resolved_by"] = ev.details.get("decidedBy") if ev.action == "approve" and ev.details.get("decidedBy") \
            else actor.id
    if ev.action == "reopen":
        out.update(resolved_at=None, resolution=None, resolved_by=None,
                   due_at=aging.due_at(now, taxonomy.get(row["type"]).sla_hours))
    if ev.action == "reassign":
        out["owner_role"] = ev.owner_role
    return out


# ---- the inbox view ----------------------------------------------------------------------------

SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


def due_of(row: dict) -> datetime:
    """The stored due time, or the type's SLA from when it was raised (rows another day inserted)."""
    if row.get("due_at"):
        return aging.as_utc(row["due_at"])
    return aging.due_at(row["raised_at"], taxonomy.get(row["type"]).sla_hours)


def view(row: dict, now: datetime) -> dict:
    """What the inbox shows for one exception: age, SLA left, bucket, breach and escalation."""
    t = taxonomy.get(row["type"])
    end = row.get("resolved_at") or now
    # waiting time does not count against the owner
    clock_end = row["waiting_since"] if row.get("waiting_since") else end
    age_s = aging.business_seconds(row["raised_at"], end)
    due = due_of(row)
    left_s = aging.business_seconds(clock_end, due) - aging.business_seconds(due, clock_end)
    breached = row["status"] in OPEN_STATUSES and row["status"] != "waiting" and left_s < 0
    return {
        "id": row["id"], "key": row["exception_key"], "type": t.code, "typeTitle": t.title, "stage": t.stage,
        "title": row["title"], "status": row["status"], "owner": row["owner_role"], "severity": t.severity,
        "supplier": row.get("supplier_code"), "po": row.get("po_number"), "shipment": row.get("shipment_ref"),
        "amountMinor": row.get("amount_minor"), "currency": row.get("currency"),
        "raisedAt": aging.as_utc(row["raised_at"]).isoformat(), "dueAt": due.isoformat(),
        "ageSeconds": age_s, "age": aging.describe(age_s), "bucket": aging.bucket(age_s),
        "slaLeftSeconds": left_s, "breached": breached,
        "escalatedTo": taxonomy.ESCALATES_TO[row["owner_role"]] if breached else None,
        "waitingOn": row.get("waiting_on"),
    }


def inbox_order(v: dict) -> tuple:
    """Breached first, then severity, then money at risk, then oldest."""
    return (not v["breached"], SEVERITY_RANK[v["severity"]], -(v["amountMinor"] or 0), -v["ageSeconds"])
