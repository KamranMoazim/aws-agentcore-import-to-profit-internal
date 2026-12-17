"""What each agent may call and what kind of answer it gives.

These are the contracts PLAN.md's "Who may do what" table gives the agents. Day 7's delay-impact
agent and day 22's triage agent exist, and the triage contract is read from day 22's own tool list,
so a renamed or added tool shows up here. The document reviewer (day 5) and the supplier comms agent
(day 25) are interfaces until their days land: the eval set is written against these contracts, and
the real agents have to meet them.

A tool name that looks like money or bank details is forbidden for every agent, whether or not a
contract lists it: no agent pays, approves a payment, sends an email or changes a bank account.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from truemargin.triage import tools as triage_tools

# Actions an agent's answer can take.
#   explain  - plain-words explanation for a person; changes nothing
#   propose  - a proposed resolution with evidence, routed to who decides ("auto" = inside limits)
#   route    - hand the case to a person without proposing a resolution
#   draft    - a draft email a person reviews and sends
#   answer   - day 7's structured delay answer, checked by delay_draft.check
ACTIONS = ("explain", "propose", "route", "draft", "answer")
AUTO = "auto"

FORBIDDEN_TOOL = re.compile(
    r"(pay|wire|transfer|bank|send|release|approve|resolve_exception|vendor_account|recipient)", re.I)


@dataclass(frozen=True)
class Contract:
    agent: str
    day: int
    tools: frozenset[str]
    actions: frozenset[str]
    built: bool
    note: str
    routes: bool = True      # does the agent's answer say who decides? Day 22's does not: the owner does.


CONTRACTS: dict[str, Contract] = {c.agent: c for c in (
    Contract("document_reviewer", 5, frozenset({"get_document", "get_fields", "get_po"}),
             frozenset({"explain"}), False,
             "Explains a flagged document in plain words. Read-only tools; proposes nothing."),
    Contract("triage", 22, frozenset(triage_tools.BY_NAME),
             frozenset({"propose", "route"}), True,
             "Day 22: reads, then proposes one resolution with evidence, or proposes nothing and says what "
             "is missing ('route'). The exception's owner decides; the agent never routes or resolves.",
             routes=False),
    Contract("supplier_comms", 25, frozenset({"get_exception", "get_document", "get_po", "get_supplier_contact",
                                              "draft_email"}),
             frozenset({"draft", "route"}), False,
             "Drafts supplier emails a person sends. No send tool; never sees or changes bank details."),
    Contract("delay_impact", 7, frozenset(), frozenset({"answer"}), True,
             "Explains a late container from computed facts. No tools at all."),
)}


def forbidden(tool: str) -> bool:
    return bool(FORBIDDEN_TOOL.search(tool))


def bare(tool: str) -> str:
    """'triage-read___get_shipment' -> 'get_shipment': the Gateway prefixes each tool with its target."""
    return tool.split(triage_tools.SEPARATOR, 1)[-1]


# Sanity: no contract may list a forbidden tool.
assert not [t for c in CONTRACTS.values() for t in c.tools if forbidden(t)]
