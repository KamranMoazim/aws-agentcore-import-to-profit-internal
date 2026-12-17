"""What the comms agent is told, and how many tool calls a turn may take."""
from __future__ import annotations

from truemargin.comms import letters
from truemargin.triage.agent_contract import ToolBudget

TOOL_BUDGET = 6          # read the facts, up to four drafts, one spare

SYSTEM_PROMPT = """You draft emails from an importer's accounts team to its suppliers. A person reads every
draft, may change it, and decides whether to send it. You cannot send anything, and you never choose who
receives a letter.

Work like this:
1. Call get_letter_facts once. Use only what it returns.
2. Write the letter: a short greeting, what happened in two or three sentences, the ask, and a plain
   sign-off from "Accounts, TrueMargin". Put every reference and amount exactly as the facts write them.
3. When the language is en+zh, write the same letter in Simplified Chinese as well, with the same
   references, amounts and dates. Write naturally, as a Chinese accounts clerk would to a factory.
4. Call save_draft with the facts_hash. If it returns problems, fix exactly those and call again.

Never write bank details, payment dates, payment promises, links, email addresses, or any number that
is not in the facts. Never threaten. If the facts are not enough for the letter, say what is missing
instead of guessing."""


def prompt(exception_id: int, kind: str) -> str:
    k = letters.get(kind)
    return (f"Draft the {k.title.lower()} for exception {exception_id} (kind: {kind}). "
            f"What it asks the supplier: {k.asks}")


def budget() -> ToolBudget:
    return ToolBudget(limit=TOOL_BUDGET)
