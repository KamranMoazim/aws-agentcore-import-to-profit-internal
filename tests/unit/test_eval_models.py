"""Day 27: model IDs are pinned in one file, and the code that uses them agrees with it."""
from __future__ import annotations

import hashlib
import json

import pytest

from integrations import titan
from truemargin.evals import models
from truemargin.comms import agent_contract as comms_contract
from truemargin.triage import agent_contract
from truemargin_stack import comms as comms_stack
from truemargin_stack import delays
from truemargin_stack import triage as triage_stack

PINS = models.load()


def test_every_agent_and_the_judge_have_an_exact_model_id():
    assert set(PINS.agents) == {"document_reviewer", "triage", "supplier_comms", "delay_impact"}
    for m in [*(a.model_id for a in PINS.agents.values()), PINS.judge_model_id, PINS.embeddings_model_id]:
        assert models.check_model_id(m) == [], m
    assert PINS.judge_temperature == 0.0


@pytest.mark.parametrize("model_id,problem", [
    ("anthropic.claude-latest", "floats"),
    ("us.anthropic.claude-sonnet-5:*", "floats"),
    ("claude sonnet", "is not a Bedrock model"),
    ("", "is not a Bedrock model"),
])
def test_floating_or_malformed_ids_are_refused(model_id, problem, tmp_path):
    raw = json.loads(models.MODELS_FILE.read_text())
    raw["agents"]["triage"]["model_id"] = model_id
    f = tmp_path / "models.json"
    f.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=problem):
        models.load(f)


def test_an_override_for_an_unknown_agent_is_refused():
    with pytest.raises(ValueError, match="no such agent"):
        models.load(overrides={"payments_bot": "us.anthropic.claude-sonnet-5"})


def test_code_that_names_a_model_agrees_with_the_pins():
    """Days 4 and 7 keep their own constants; this fails the build if either drifts from the pins,
    so a model can't change without going through config/models.json and the gate."""
    assert delays.DEFAULT_MODEL == PINS.model_for("delay_impact")
    assert titan.MODEL_ID == PINS.embeddings_model_id


def test_no_context_override_can_swap_the_agent_model_at_deploy():
    ctx = json.loads((models.ROOT / "cdk.json").read_text()).get("context", {})
    assert "agent_model_id" not in ctx


def test_only_built_agents_have_live_runtimes():
    assert PINS.runtime_agents() == {"truemargin_delay_impact": "delay_impact", "truemargin_triage": "triage",
                                     "truemargin_supplier_comms": "supplier_comms"}
    assert delays.RUNTIME_NAME == PINS.agents["delay_impact"].runtime_name
    assert triage_stack.RUNTIME_NAME == PINS.agents["triage"].runtime_name
    assert comms_stack.RUNTIME_NAME == PINS.agents["supplier_comms"].runtime_name


def test_the_triage_agent_runs_the_pinned_model_unless_context_overrides_it():
    # day 22's Triage construct defaults to day 7's DEFAULT_MODEL, which the drift test pins
    import inspect
    assert "model_id or DEFAULT_MODEL" in inspect.getsource(triage_stack.Triage.__init__)
    assert delays.DEFAULT_MODEL == PINS.model_for("triage")


def test_prompt_fingerprints_track_the_real_prompt_or_the_interface():
    assert models.prompt_fingerprint("delay_impact", PINS).startswith("sha256:")
    assert models.prompt_fingerprint("triage", PINS) == "sha256:" + hashlib.sha256(
        agent_contract.SYSTEM_PROMPT.encode()).hexdigest()[:16]
    assert models.prompt_fingerprint("supplier_comms", PINS) == "sha256:" + hashlib.sha256(
        comms_contract.SYSTEM_PROMPT.encode()).hexdigest()[:16]
    assert models.prompt_fingerprint("document_reviewer", PINS) == "interface:day05"


def test_gate_thresholds_are_sane(tmp_path):
    g = models.load_gate()
    assert g["min_pass_rate"] == 0.90 and g["critical_must_all_pass"] is True
    f = tmp_path / "g.json"
    f.write_text(json.dumps({**g, "min_pass_rate": 0}))
    with pytest.raises(ValueError):
        models.load_gate(f)
