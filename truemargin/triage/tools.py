"""The triage agent's tools, defined once.

The same definitions become the AgentCore Gateway's Lambda targets (the CDK reads `gateway_tools`)
and the dispatch table of the tool Lambdas. Five tools read; one proposes. None of them resolves,
pays or writes to a supplier: the agent's only effect on the world is a proposal a person decides.

Every record a read tool returns carries a `ref` ("document:5", "po_line:PO-1042/2"). A proposal
cites refs, and `propose_resolution` checks each one exists before it writes the decision record.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Gateway tool names reach the Lambda as "<target>___<tool>".
SEPARATOR = "___"
READ_TARGET = "triage-read"
PROPOSE_TARGET = "triage-propose"
RESOLVE_TARGET = "triage-resolve"        # day 23: only inside the decision rights, checked twice


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict
    required: tuple[str, ...]
    target: str

    @property
    def writes(self) -> bool:
        return self.target != READ_TARGET


_ID = {"type": "integer", "description": "The exception's id in the inbox"}

TOOLS: tuple[Tool, ...] = (
    Tool("get_exception",
         "One exception: its type, owner, status, amount, what raised it, the evidence the check stored, "
         "its history, and the resolutions its type allows.",
         {"exception_id": _ID}, ("exception_id",), READ_TARGET),
    Tool("get_documents",
         "The supplier documents behind an exception: invoices and packing lists for its PO, their lines, "
         "the checks that failed, and fields the extractor was unsure of with the page they are on.",
         {"exception_id": _ID}, ("exception_id",), READ_TARGET),
    Tool("get_purchase_order",
         "A purchase order as agreed: lines, prices, payment terms, the current three-way match and its "
         "variances, and the warehouse receipts counted against it.",
         {"po_number": {"type": "string", "description": "PO number, like PO-1042"}}, ("po_number",), READ_TARGET),
    Tool("get_shipment",
         "A shipment: booking, containers, the latest milestones, ETA changes and any delay found.",
         {"shipment_ref": {"type": "string", "description": "Shipment reference, like SHP-1042"}},
         ("shipment_ref",), READ_TARGET),
    Tool("get_supplier_history",
         "How past exceptions with this supplier were resolved: counts by type over the last year and the "
         "most recent closed ones with their resolution.",
         {"supplier_code": {"type": "string", "description": "Supplier code, like FSLY"},
          "exclude_exception_id": {"type": "integer", "description": "Leave out this exception"}},
         ("supplier_code",), READ_TARGET),
    Tool("propose_resolution",
         "Propose how a person should resolve an open exception. Writes a decision record and moves the "
         "exception to 'proposed'; it does not resolve anything. Cite at least one ref returned by the read "
         "tools as evidence. Memory notes are never evidence.",
         {"exception_id": _ID,
          "resolution": {"type": "string", "description": "One of the resolutions the type allows"},
          "details": {"type": "object", "description": "The fields that resolution needs, for example "
                      "{\"amount_minor\": 11000, \"currency\": \"USD\"} for accepted_variance"},
          "reasoning": {"type": "string", "description": "Why, in two to five plain sentences for the owner"},
          "evidence": {"type": "array", "items": {"type": "string"},
                       "description": "Refs from the read tools, like document:5 or po_line:PO-1042/2"}},
         ("exception_id", "resolution", "reasoning", "evidence"), PROPOSE_TARGET),
    Tool("resolve_within_tolerance",
         "Day 23. Accept a small variance without a person, only where the decision rights allow it: "
         "quantity under 2% and under 200.00 USD, unit price under 1% and under 50.00 USD a line, freight "
         "under 5% and under 300.00 USD. Give the variance in basis points and its USD amount exactly as the "
         "read tools returned them. The Gateway's policy and the tool both check; anything else is refused "
         "and you should propose instead.",
         {"exception_id": _ID,
          "exception_type": {"type": "string", "description": "The type get_exception returned, like match.price"},
          "variance_bp": {"type": "integer", "description": "The variance in basis points (182 is 1.82%)"},
          "amount_usd_minor": {"type": "integer", "description": "The variance in US cents"},
          "reasoning": {"type": "string", "description": "Why this is inside the limits, for the owner"},
          "evidence": {"type": "array", "items": {"type": "string"},
                       "description": "Refs from the read tools, like variance:3"}},
         ("exception_id", "exception_type", "variance_bp", "amount_usd_minor", "reasoning", "evidence"),
         RESOLVE_TARGET),
)
BY_NAME = {t.name: t for t in TOOLS}
READ_TOOLS = tuple(t.name for t in TOOLS if not t.writes)

# Resolutions only a person or the system records. An agent cannot make a call-back, and a recount
# that clears a variance is the matcher's to record, not anyone's to propose.
NOT_PROPOSABLE = ("verified_by_callback", "cleared_by_rematch")
# Fields that name something a person creates when they act (the debit note's number, the journal
# entry). A proposal leaves them empty; the approver fills them in (day 24).
APPROVER_FILLS = ("debit_note_ref", "document_ref", "booking_ref", "journal_ref", "adjustment_ref",
                  "entry_number", "external_ref", "reported_to")


def tool_name(context_name: str) -> str:
    """'triage-read___get_shipment' -> 'get_shipment'. Raises KeyError for a tool we don't serve."""
    name = context_name.split(SEPARATOR, 1)[-1]
    if name not in BY_NAME:
        raise KeyError(f"unknown tool {context_name!r}")
    return name


def _schema(prop: dict) -> dict:
    out = {"type": prop["type"]}
    if "description" in prop:
        out["description"] = prop["description"]
    if "items" in prop:
        out["items"] = _schema(prop["items"])
    return out


def gateway_tools(target: str) -> list[dict]:
    """Inline tool definitions for one Gateway Lambda target, as CloudFormation wants them."""
    return [{"name": t.name, "description": t.description,
             "inputSchema": {"type": "object", "required": list(t.required),
                             "properties": {k: _schema(v) for k, v in t.properties.items()}}}
            for t in TOOLS if t.target == target]


def validate_args(name: str, args: dict) -> dict:
    """Check the arguments a tool got against its definition. Returns the known arguments only."""
    t = BY_NAME[name]
    missing = [r for r in t.required if args.get(r) in (None, "", [])]
    if missing:
        raise ValueError(f"{name} needs {', '.join(missing)}")
    types = {"integer": int, "string": str, "object": dict, "array": list}
    out = {}
    for k, v in args.items():
        if k not in t.properties or v is None:
            continue
        want = types[t.properties[k]["type"]]
        if want is int and isinstance(v, str) and v.isdigit():
            v = int(v)
        if not isinstance(v, want) or (want is int and isinstance(v, bool)):
            raise ValueError(f"{name}: {k} must be {t.properties[k]['type']}")
        out[k] = v
    return out


# ---- evidence refs ---------------------------------------------------------------------------

REF_KINDS = ("exception", "event", "document", "field", "check", "cross_check", "invoice_line",
             "packing_line", "po", "po_line", "payment_term", "match", "variance", "receipt", "shipment",
             "container", "milestone", "eta", "delay", "supplier")
_REF = re.compile(r"^(?P<kind>[a-z_]+):(?P<key>[A-Za-z0-9._\-/\[\]]+)$")


def parse_ref(ref: str) -> tuple[str, str]:
    """'po_line:PO-1042/2' -> ('po_line', 'PO-1042/2'). Raises ValueError for anything else."""
    m = _REF.match(ref or "")
    if not m:
        raise ValueError(f"{ref!r} is not a ref")
    if m["kind"] == "memory":
        raise ValueError("memory notes are leads, not evidence; cite what the read tools returned")
    if m["kind"] not in REF_KINDS:
        raise ValueError(f"{ref!r}: unknown kind {m['kind']!r}")
    return m["kind"], m["key"]
