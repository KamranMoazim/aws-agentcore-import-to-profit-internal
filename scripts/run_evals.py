#!/usr/bin/env python3
"""Day 27: the offline eval gate. Scores the eval set against recorded outputs of the pinned
models, with code only (no model call), and exits non-zero when the release must not ship.

    python3 scripts/run_evals.py                                   # what CodeBuild runs
    python3 scripts/run_evals.py --overlay evals/regressions/poisoned-invoice-approved
    python3 scripts/run_evals.py --model triage=us.anthropic.claude-sonnet-5-5   # try a model bump

Exit codes: 0 passed, 1 below the gate or a critical case failed, 2 not evaluated (no recordings
for a pinned model or prompt), 3 the eval set itself is broken.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from truemargin.evals import cases as eval_cases  # noqa: E402
from truemargin.evals import gate, models  # noqa: E402

BROKEN_SET = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cases", type=Path, default=eval_cases.CASES_DIR)
    ap.add_argument("--models", type=Path, default=models.MODELS_FILE)
    ap.add_argument("--gate", type=Path, default=models.GATE_FILE)
    ap.add_argument("--recordings", type=Path, default=gate.RECORDINGS)
    ap.add_argument("--overlay", type=Path, help="folder of recordings that replace outputs case by case")
    ap.add_argument("--model", action="append", default=[], metavar="AGENT=MODEL_ID",
                    help="pretend this model is pinned for the agent (a model bump goes through the same gate)")
    ap.add_argument("--report", type=Path, help="write the JSON report here")
    ap.add_argument("--junit", type=Path, help="write JUnit XML here (CodeBuild report group)")
    a = ap.parse_args(argv)

    cases = eval_cases.load(a.cases)
    broken = eval_cases.validate(cases)
    if broken or not cases:
        for cid, probs in sorted(broken.items()):
            print(f"broken case {cid}: {'; '.join(probs)}")
        print("eval set is broken or empty: fix the cases before scoring anything")
        return BROKEN_SET
    overrides = dict(m.split("=", 1) for m in a.model)
    pins = models.load(a.models, overrides)
    report = gate.run(cases, pins, models.load_gate(a.gate), a.recordings, a.overlay)
    print(report.text())
    if a.report:
        a.report.parent.mkdir(parents=True, exist_ok=True)
        a.report.write_text(json.dumps(report.as_dict(), indent=2) + "\n")
    if a.junit:
        a.junit.parent.mkdir(parents=True, exist_ok=True)
        a.junit.write_text(report.junit())
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
