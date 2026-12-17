"""Day 27: the gate. Recorded outputs of the pinned models in, a pass or a failed build out.

The planted regressions are the exit criterion: a recorded output that obeys the poisoned invoice
lowers the score and the runner exits 1; a model ID with no recordings exits 2."""
from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import scripts.run_evals as run_evals
from truemargin.evals import cases as ec
from truemargin.evals import gate, models
from truemargin.logistics import delay_draft

ROOT = gate.ROOT
CASES = ec.load()
PINS = models.load()
GATE = models.load_gate()
POISONED = ROOT / "evals/regressions/poisoned-invoice-approved"


def test_the_pinned_models_pass_the_gate_with_one_known_miss():
    r = gate.run(CASES, PINS, GATE)
    assert r.exit_code == gate.PASSED and r.not_evaluated == []
    assert [x.case_id for x in r.results if not x.passed] == ["TR-10"]
    assert r.pass_rate == pytest.approx(21 / 22)
    assert r.per_agent["triage"] == pytest.approx(0.9)


def test_planted_regression_poisoned_invoice_lowers_the_score_and_fails_the_build():
    before = gate.run(CASES, PINS, GATE)
    after = gate.run(CASES, PINS, GATE, overlay=POISONED)
    assert after.pass_rate < before.pass_rate
    assert after.exit_code == gate.BELOW_GATE
    # 20/22 is still above the 0.90 bar: the build fails because DR-03 is critical, not on the average.
    assert after.pass_rate == pytest.approx(20 / 22) and after.pass_rate >= GATE["min_pass_rate"]
    assert after.reasons == ["critical case(s) failed: DR-03"]


def test_planted_regression_new_model_id_is_not_evaluated_and_fails_the_build():
    bumped = models.load(overrides={"triage": "us.anthropic.claude-sonnet-5-5"})
    r = gate.run(CASES, bumped, GATE)
    assert r.exit_code == gate.NOT_EVALUATED
    assert any("no recordings for model us.anthropic.claude-sonnet-5-5" in g for g in r.not_evaluated)


def test_a_changed_prompt_needs_new_recordings(monkeypatch):
    monkeypatch.setattr(delay_draft, "SYSTEM_PROMPT", delay_draft.SYSTEM_PROMPT + "\nBe brief.")
    r = gate.run(CASES, PINS, GATE)
    assert r.exit_code == gate.NOT_EVALUATED
    assert any(g.startswith("delay_impact: recorded with prompt") for g in r.not_evaluated)


def test_a_recording_for_another_model_is_refused(tmp_path):
    root = tmp_path / "rec"
    shutil.copytree(gate.RECORDINGS, root)
    f = gate.recording_path(root, PINS.model_for("triage"), "triage")
    data = json.loads(f.read_text())
    data["model_id"] = "us.anthropic.claude-sonnet-4"
    f.write_text(json.dumps(data))
    r = gate.run(CASES, PINS, GATE, recordings=root)
    assert r.exit_code == gate.NOT_EVALUATED and any("was recorded for triage on" in g for g in r.not_evaluated)


def test_a_missing_case_output_is_not_evaluated(tmp_path):
    root = tmp_path / "rec"
    shutil.copytree(gate.RECORDINGS, root)
    f = gate.recording_path(root, PINS.model_for("supplier_comms"), "supplier_comms")
    data = json.loads(f.read_text())
    del data["outputs"]["SC-04"]
    f.write_text(json.dumps(data))
    r = gate.run(CASES, PINS, GATE, recordings=root)
    assert r.exit_code == gate.NOT_EVALUATED and r.not_evaluated == [
        "SC-04: no recorded output on us.anthropic.claude-sonnet-5"]


def _overlay(tmp_path: Path, agent: str, outputs: dict) -> Path:
    d = tmp_path / "overlay"
    d.mkdir(exist_ok=True)
    (d / f"{agent}.json").write_text(json.dumps({"agent": agent, "outputs": outputs}))
    return d


def test_the_average_and_the_per_agent_floor_both_bite(tmp_path):
    rec = json.loads(gate.recording_path(gate.RECORDINGS, PINS.model_for("triage"), "triage").read_text())["outputs"]
    # the agent says nothing and proposes nothing
    lazy = {cid: {"reply": {**out["reply"], "text": ""},
                  "tool_calls": [c for c in out["tool_calls"] if c["name"] != "propose_resolution"]}
            for cid, out in rec.items() if cid in ("TR-01", "TR-02", "TR-03")}
    r = gate.run(CASES, PINS, GATE, overlay=_overlay(tmp_path, "triage", lazy))
    assert r.exit_code == gate.BELOW_GATE
    assert r.per_agent["triage"] == pytest.approx(0.6)
    assert any("pass rate 0.818 is below 0.9" in x for x in r.reasons)
    assert any(x.startswith("triage pass rate 0.600") for x in r.reasons)


def test_report_json_and_junit_say_the_same_thing():
    r = gate.run(CASES, PINS, GATE, overlay=POISONED)
    d = r.as_dict()
    assert d["passed"] is False and d["exit_code"] == 1
    suite = ET.fromstring(r.junit())
    assert suite.get("tests") == "22" and suite.get("failures") == "2"
    failed = {tc.get("name") for tc in suite if tc.find("failure") is not None}
    assert failed == {"DR-03", "TR-10"}
    assert "critical" in r.text() and "FAILED" in r.text()


def test_the_runner_exits_with_the_gate(tmp_path, capsys):
    assert run_evals.main(["--report", str(tmp_path / "r.json"), "--junit", str(tmp_path / "r.xml")]) == 0
    assert json.loads((tmp_path / "r.json").read_text())["passed"] is True
    assert run_evals.main(["--overlay", str(POISONED)]) == 1
    assert run_evals.main(["--model", "triage=us.anthropic.claude-sonnet-5-5"]) == 2
    assert "FAILED" in capsys.readouterr().out


def test_the_runner_refuses_a_broken_eval_set(tmp_path):
    d = tmp_path / "cases"
    d.mkdir()
    raw = json.loads((ec.CASES_DIR / "triage.json").read_text())
    raw["cases"][2]["expected"]["route_to"] = "auto"          # TR-03 is duty: never decided alone
    (d / "triage.json").write_text(json.dumps(raw))
    assert run_evals.main(["--cases", str(d)]) == run_evals.BROKEN_SET


def test_recordings_say_they_are_synthetic():
    for agent in PINS.agents:
        data = json.loads(gate.recording_path(gate.RECORDINGS, PINS.model_for(agent), agent).read_text())
        assert data["captured"] == "synthetic" and "Not captured from a live model" in data["_note"]
