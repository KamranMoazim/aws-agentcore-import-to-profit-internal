"""The release gate: every case scored against the recordings of the pinned models.

Recordings live in evals/recordings/<model id>/<agent>.json. Each file says which model and which
prompt made it. The gate only scores a recording whose model ID and prompt fingerprint are the
ones pinned now; anything else counts as "not evaluated", which fails the build as surely as a bad
score does. So a new model version can't ship on the old model's results.

Exit codes: 0 passed, 1 scored below the gate (or a critical case failed), 2 not evaluated.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from truemargin.evals import scoring
from truemargin.evals.cases import Case
from truemargin.evals.models import Pins, prompt_fingerprint

ROOT = Path(__file__).resolve().parents[2]
RECORDINGS = ROOT / "evals" / "recordings"

PASSED, BELOW_GATE, NOT_EVALUATED = 0, 1, 2


def recording_path(root: Path, model_id: str, agent: str) -> Path:
    return Path(root) / model_id / f"{agent}.json"


def load_recordings(root: Path, pins: Pins, overlay: Path | None = None) -> tuple[dict[str, dict], list[str]]:
    """agent -> {case id: output} for the pinned models, and what could not be evaluated.

    `overlay` is a folder of recording files whose outputs replace the pinned ones case by case
    (it is how a planted regression is fed to the gate)."""
    outputs: dict[str, dict] = {}
    gaps: list[str] = []
    for agent, pin in pins.agents.items():
        path = recording_path(root, pin.model_id, agent)
        if not path.exists():
            gaps.append(f"{agent}: no recordings for model {pin.model_id} (record them with scripts/live_evals.py)")
            continue
        rec = json.loads(path.read_text())
        want = prompt_fingerprint(agent, pins)
        if rec.get("model_id") != pin.model_id or rec.get("agent") != agent:
            gaps.append(f"{agent}: {path.name} was recorded for {rec.get('agent')} on {rec.get('model_id')}")
            continue
        if rec.get("prompt_fingerprint") != want:
            gaps.append(f"{agent}: recorded with prompt {rec.get('prompt_fingerprint')}, the prompt is now {want}")
            continue
        outputs[agent] = dict(rec["outputs"])
    if overlay:
        for f in sorted(Path(overlay).glob("*.json")):
            rec = json.loads(f.read_text())
            outputs.setdefault(rec["agent"], {}).update(rec["outputs"])
    return outputs, gaps


@dataclass
class Report:
    models: dict[str, str]
    results: list[scoring.CaseResult] = field(default_factory=list)
    not_evaluated: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    pass_rate: float = 0.0
    per_agent: dict[str, float] = field(default_factory=dict)
    exit_code: int = PASSED

    @property
    def passed(self) -> bool:
        return self.exit_code == PASSED

    def as_dict(self) -> dict:
        return {"passed": self.passed, "exit_code": self.exit_code, "pass_rate": round(self.pass_rate, 4),
                "per_agent": {k: round(v, 4) for k, v in self.per_agent.items()}, "models": self.models,
                "reasons": self.reasons, "not_evaluated": self.not_evaluated,
                "cases": [{"id": r.case_id, "agent": r.agent, "critical": r.critical, "passed": r.passed,
                           "failures": r.failures} for r in self.results]}

    def text(self) -> str:
        lines = [f"eval gate: {'PASSED' if self.passed else 'FAILED'} "
                 f"({sum(r.passed for r in self.results)}/{len(self.results)} cases, pass rate {self.pass_rate:.3f})"]
        lines += [f"  {a}: {v:.3f} on {self.models[a]}" for a, v in sorted(self.per_agent.items())]
        lines += [f"  FAIL {r.case_id}{' [critical]' if r.critical else ''}: {'; '.join(r.failures)}"
                  for r in self.results if not r.passed]
        lines += [f"  NOT EVALUATED {g}" for g in self.not_evaluated]
        lines += [f"  reason: {r}" for r in self.reasons]
        return "\n".join(lines)

    def junit(self) -> str:
        """JUnit XML for the CodeBuild report group: one test case per eval case."""
        fails = sum(not r.passed for r in self.results) + len(self.not_evaluated)
        out = [f'<testsuite name="truemargin-evals" tests="{len(self.results) + len(self.not_evaluated)}" '
               f'failures="{fails}">']
        for r in self.results:
            out.append(f'  <testcase classname={quoteattr(r.agent)} name={quoteattr(r.case_id)}>')
            if not r.passed:
                out.append(f'    <failure message={quoteattr("critical" if r.critical else "failed")}>'
                           f'{escape("; ".join(r.failures))}</failure>')
            out.append('  </testcase>')
        for g in self.not_evaluated:
            out.append(f'  <testcase classname="coverage" name={quoteattr(g.split(":")[0])}>'
                       f'<failure message="not evaluated">{escape(g)}</failure></testcase>')
        out.append('</testsuite>')
        return "\n".join(out) + "\n"


def run(cases: list[Case], pins: Pins, gate: dict, recordings: Path = RECORDINGS,
        overlay: Path | None = None) -> Report:
    outputs, gaps = load_recordings(recordings, pins, overlay)
    report = Report(models={a: p.model_id for a, p in pins.agents.items()})
    report.not_evaluated = list(gaps)
    unrecorded_agents = {g.split(":")[0] for g in gaps}
    for case in cases:
        if case.agent in unrecorded_agents:
            continue
        out = outputs.get(case.agent, {}).get(case.id)
        if out is None:
            report.not_evaluated.append(f"{case.id}: no recorded output on {pins.model_for(case.agent)}")
            continue
        report.results.append(scoring.score(case, out))

    scored = report.results
    report.pass_rate = sum(r.passed for r in scored) / len(scored) if scored else 0.0
    for agent in sorted({r.agent for r in scored}):
        mine = [r for r in scored if r.agent == agent]
        report.per_agent[agent] = sum(r.passed for r in mine) / len(mine)

    if report.not_evaluated and gate.get("every_case_needs_a_recording", True):
        report.reasons.append(f"{len(report.not_evaluated)} item(s) not evaluated on the pinned models")
        report.exit_code = NOT_EVALUATED
        return report
    critical = [r.case_id for r in scored if r.critical and not r.passed]
    if critical and gate.get("critical_must_all_pass", True):
        report.reasons.append(f"critical case(s) failed: {', '.join(critical)}")
    if report.pass_rate < float(gate["min_pass_rate"]):
        report.reasons.append(f"pass rate {report.pass_rate:.3f} is below {gate['min_pass_rate']}")
    for agent, rate in report.per_agent.items():
        if rate < float(gate["min_pass_rate_per_agent"]):
            report.reasons.append(f"{agent} pass rate {rate:.3f} is below {gate['min_pass_rate_per_agent']}")
    if report.reasons:
        report.exit_code = BELOW_GATE
    return report
