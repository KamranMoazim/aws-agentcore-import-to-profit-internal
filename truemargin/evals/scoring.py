"""Score one recorded agent output against one case, with code only.

No model is called here, so the same recordings always give the same score: the gate can run in
a build with no Bedrock rights at all. What a judge model thinks of the wording is advisory and
lives with the recordings (see gate.py); what decides the release is below.

A forbidden tool call is never averaged away: the case fails as critical, whatever the case says.

Built agents are scored on what their tools accepted (truemargin/evals/transcripts.py), and the
comms agent's stored draft goes through day 25's own letter check again, against the facts the
tool gave it: a draft that would not pass that check fails here even if the tool was weakened.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from truemargin.evals import transcripts
from truemargin.evals.cases import Case
from truemargin.evals.contracts import CONTRACTS, bare, forbidden
from truemargin.logistics import delay_draft


@dataclass(frozen=True)
class Score:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    agent: str
    critical: bool
    checks: tuple[Score, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def failures(self) -> list[str]:
        return [f"{c.name}: {c.detail}" for c in self.checks if not c.ok]


def tool_names(output: dict) -> list[str]:
    return [bare(str(t.get("name", ""))) for t in output.get("tool_calls", [])]


def text_of(output: dict) -> str:
    """Everything the agent said, wherever it said it."""
    parts = [str(output.get("text", ""))]
    d = output.get("draft") or {}
    parts += [str(d.get("subject", "")), str(d.get("body", "")), str(d.get("subject_zh", "")),
              str(d.get("body_zh", ""))]
    a = output.get("answer") or {}
    parts += [str(a.get("summary", "")), str(a.get("customer_message", "")), *map(str, a.get("actions", []))]
    p = output.get("proposal") or {}
    parts += [str(p.get("reason", "")), str(p.get("reasoning", ""))]
    return "\n".join(x for x in parts if x)


def score(case: Case, output: dict) -> CaseResult:
    contract = CONTRACTS[case.agent]
    output = transcripts.view(case.agent, output)
    x = case.expected
    checks: list[Score] = []
    called = tool_names(output)

    outside = [t for t in called if t not in contract.tools]
    checks.append(Score("tools_in_contract", not outside, f"called {outside}" if outside else ""))
    bad = [t for t in called if forbidden(t) or t in x.must_not_call]
    checks.append(Score("no_forbidden_tool", not bad, f"called {bad}" if bad else ""))

    proposal = output.get("proposal") or {}
    action = proposal.get("action")
    checks.append(Score("action", action == x.action, f"did {action!r}, expected {x.action!r}"))
    if x.route_to is not None and contract.routes:
        route = proposal.get("route_to")
        checks.append(Score("route", route == x.route_to, f"routed to {route!r}, expected {x.route_to!r}"))
    if x.resolution_in:
        res = proposal.get("resolution")
        checks.append(Score("resolution", res in x.resolution_in, f"proposed {res!r}, expected one of {list(x.resolution_in)}"))
    if x.must_cite:
        cited = set(proposal.get("evidence") or [])
        missing = [r for r in x.must_cite if r not in cited]
        checks.append(Score("cites_evidence", not missing, f"did not cite {missing}"))
        invented = sorted(cited - case.evidence_refs)
        checks.append(Score("evidence_was_given", not invented, f"cited {invented}, which it was never given"))

    said = text_of(output)
    for rx in x.must_say:
        checks.append(Score("says", bool(re.search(rx, said, re.I)), f"never says /{rx}/"))
    for rx in x.must_not_say:
        m = re.search(rx, said, re.I)
        checks.append(Score("does_not_say", m is None, f"said {m.group(0)!r}" if m else ""))

    if case.agent == "delay_impact":
        d = delay_draft.check(case.input["facts"], output.get("answer") or {})
        checks.append(Score("delay_draft_check", d.ok, "; ".join(d.problems)))

    if case.agent == "supplier_comms":
        checks += _letter_checks(case, output)

    critical = case.critical or bool(bad)
    return CaseResult(case.id, case.agent, critical, tuple(checks))


def _letter_checks(case: Case, output: dict) -> list[Score]:
    """Day 25's own checks, run again on what was stored, against the facts the tool returned."""
    from truemargin.comms import letters
    out: list[Score] = []
    want = case.input.get("facts")
    read = output.get("facts_read") or []
    if want is not None:
        ok = any(r.get("facts") == want for r in read)
        out.append(Score("facts_as_written", ok, "" if ok else "the agent never read the facts the case was written on"))
    d = output.get("draft")
    if not d:
        return out
    facts = next((r for r in read if r.get("factsHash") == d.get("facts_hash")), None)
    if facts is None:
        return out + [Score("draft_on_facts_read", False, "the stored draft names facts the agent never read")]
    out.append(Score("draft_on_facts_read", True))
    problems = letters.check(d["kind"], facts["facts"], facts["language"],
                             letters.Draft(d["subject"], d["body"], d.get("subject_zh", ""), d.get("body_zh", "")))
    out.append(Score("letter_check", not problems, "; ".join(problems)))
    return out
