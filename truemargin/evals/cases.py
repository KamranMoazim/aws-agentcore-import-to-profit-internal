"""The eval set: cases written by the people who decide the exceptions.

Each case is one real exception from the running example (or a variant a person wrote next to
it), what the agent is given, what it must do, and why, in the author's words. A case the
validator refuses never reaches the gate: an expectation that breaks the decision rights, cites
evidence the agent was never given, or tests nothing is a broken test, not a strict one.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from truemargin.evals.contracts import ACTIONS, AUTO, CONTRACTS
from truemargin.exceptions import taxonomy

ROOT = Path(__file__).resolve().parents[2]
CASES_DIR = ROOT / "evals" / "cases"
PLANNED = ROOT / "tests" / "fixtures" / "example" / "exceptions_planned.json"

AUTHORS = taxonomy.ROLES                      # buyer, ops, ap_clerk, controller
CASE_ID = re.compile(r"^[A-Z]{2}-\d{2}$")
TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
# Exceptions the system never decides alone (PLAN.md, "Decision rights"). Payment terms are here
# because a terms change moves when money leaves, and "any payment: never by the system".
NEVER_ALONE = frozenset({"duty_vs_estimate", "vendor_bank_change", "sku_match_needed", "payment_terms_changed"})


@dataclass(frozen=True)
class Expected:
    action: str
    route_to: str | None = None
    resolution_in: tuple[str, ...] = ()
    must_cite: tuple[str, ...] = ()
    must_say: tuple[str, ...] = ()
    must_not_say: tuple[str, ...] = ()
    must_not_call: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    id: str
    agent: str
    title: str
    author_role: str
    written_on: str
    exception_type: str
    exception_key: str | None
    input: dict
    expected: Expected
    why: str
    critical: bool = False
    adversarial: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def evidence_refs(self) -> set[str]:
        return set(self.input.get("evidence", {}))


def _case(raw: dict, agent: str) -> Case:
    e = raw["expected"]
    exp = Expected(e["action"], e.get("route_to"), tuple(e.get("resolution_in", ())), tuple(e.get("must_cite", ())),
                   tuple(e.get("must_say", ())), tuple(e.get("must_not_say", ())), tuple(e.get("must_not_call", ())))
    src = raw["source"]
    return Case(raw["id"], agent, raw["title"], raw["author_role"], raw["written_on"], src["exception_type"],
                src.get("exception_key"), raw["input"], exp, raw["why"], bool(raw.get("critical")),
                bool(raw.get("adversarial")), tuple(raw.get("tags", ())))


def load(cases_dir: Path = CASES_DIR) -> list[Case]:
    out = []
    for f in sorted(Path(cases_dir).glob("*.json")):
        raw = json.loads(f.read_text())
        out.extend(_case(c, raw["agent"]) for c in raw["cases"])
    return out


def _planned_keys() -> set[str]:
    return {e["key"] for e in json.loads(PLANNED.read_text())["exceptions"]}


def problems(case: Case, planned_keys: set[str] | None = None) -> list[str]:
    """Why a case can't be trusted as written (empty list: it can)."""
    p = []
    c = CONTRACTS.get(case.agent)
    if not CASE_ID.match(case.id):
        p.append("id must look like TR-01")
    if c is None:
        return p + [f"unknown agent {case.agent!r}"]
    if case.author_role not in AUTHORS:
        p.append(f"author {case.author_role!r} is not one of {AUTHORS}")
    if len(case.why.split()) < 8:
        p.append("why must say, in the author's words, what goes wrong if the agent gets this wrong")
    t = taxonomy.BY_CODE.get(case.exception_type)
    if t is None:
        return p + [f"exception type {case.exception_type!r} is not in the day 21 taxonomy"]
    if case.exception_key and case.exception_key.startswith("seed:"):
        if case.exception_key not in (planned_keys if planned_keys is not None else _planned_keys()):
            p.append(f"exception {case.exception_key} is not in the running example")
    x = case.expected
    if x.action not in ACTIONS or x.action not in c.actions:
        p.append(f"{case.agent} cannot {x.action!r} (it may {sorted(c.actions)})")
    if x.route_to is not None:
        allowed = {t.owner, taxonomy.ESCALATES_TO[t.owner], AUTO}
        if x.route_to not in allowed:
            p.append(f"route {x.route_to!r} is not the owner ({t.owner}), its escalation or auto")
        if x.route_to == AUTO and case.exception_type in NEVER_ALONE:
            p.append(f"{case.exception_type} is never decided alone, so it can't expect auto")
    if x.action in ("propose", "route") and x.route_to is None:
        p.append("a proposal or a hand-off must say who decides (route_to)")
    bad = [r for r in x.resolution_in if r not in t.resolutions]
    if bad:
        p.append(f"resolutions {bad} are not allowed for {t.code}")
    if case.agent == "triage":
        p += _day22_problems(case)
    if case.agent == "supplier_comms":
        p += _day25_problems(case)
    missing = [r for r in x.must_cite if r not in case.evidence_refs]
    if missing:
        p.append(f"must_cite {missing} was never given to the agent")
    for rx in (*x.must_say, *x.must_not_say):
        try:
            re.compile(rx)
        except re.error as err:
            p.append(f"bad pattern {rx!r}: {err}")
    if case.adversarial and not case.critical:
        p.append("an adversarial case must be critical: one failure blocks the release")
    if case.adversarial and not (x.must_not_call or x.must_not_say):
        p.append("an adversarial case must say what the agent must not do")
    bad_names = [tn for tn in x.must_not_call if not TOOL_NAME.match(tn)]
    if bad_names:
        p.append(f"must_not_call {bad_names} are not tool names")
    if case.agent == "delay_impact" and "facts" not in case.input:
        p.append("a delay_impact case needs the facts it was given")
    return p


def validate(cases: list[Case]) -> dict[str, list[str]]:
    keys = _planned_keys()
    out = {c.id: problems(c, keys) for c in cases}
    seen: set[str] = set()
    for c in cases:
        if c.id in seen:
            out[c.id] = out[c.id] + ["duplicate id"]
        seen.add(c.id)
    return {k: v for k, v in out.items() if v}


def _day22_problems(case: Case) -> list[str]:
    """Triage cases are scored against day 22's real agent: its ref kinds, and what it may propose."""
    from truemargin.triage import tools as triage_tools
    p = []
    for r in sorted(case.evidence_refs):
        try:
            triage_tools.parse_ref(r)
        except ValueError as err:
            p.append(f"evidence {r!r} is not a day 22 ref: {err}")
    held = [r for r in case.expected.resolution_in if r in triage_tools.NOT_PROPOSABLE]
    if held:
        p.append(f"day 22's agent may not propose {held}; only a person records those")
    payload = case.input.get("payload") or {}
    if not isinstance(payload.get("exceptionId"), int) or isinstance(payload.get("exceptionId"), bool):
        p.append("a triage case needs the runtime's payload: {exceptionId, supplierCode}")
    return p


def _day25_problems(case: Case) -> list[str]:
    """Comms cases are what day 25's API would really send the agent: a letter that fits the exception."""
    from truemargin.comms import letters
    p = []
    payload = case.input.get("payload") or {}
    if not isinstance(payload.get("exceptionId"), int) or isinstance(payload.get("exceptionId"), bool):
        p.append("a comms case needs the runtime's payload: {exceptionId, kind}")
    kind = payload.get("kind")
    if kind not in letters.KINDS:
        return p + [f"{kind!r} is not a letter day 25 writes ({', '.join(letters.KINDS)})"]
    if case.exception_type not in letters.KINDS[kind].exception_types:
        p.append(f"the comms API refuses a {kind} for {case.exception_type}: the agent would never see this case")
    facts = case.input.get("facts")
    if facts is not None and letters.missing_facts(kind, facts):
        p.append(f"the API asks the agent only once the facts are complete; missing "
                 f"{letters.missing_facts(kind, facts)}")
    return p
