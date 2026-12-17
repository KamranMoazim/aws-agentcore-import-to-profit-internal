"""Pinned model IDs (config/models.json), and the fingerprint of each agent's prompt.

A release is the model ID plus the prompt. Either one changing means the agent is a new agent as
far as the eval set is concerned, so recordings carry both and the gate refuses a recording made
with anything else.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODELS_FILE = ROOT / "config" / "models.json"
GATE_FILE = ROOT / "config" / "eval_gate.json"

# A Bedrock model or inference-profile ID: optional geo prefix, provider, model, optional version.
MODEL_ID = re.compile(r"^(?:(?:us|eu|apac|global)\.)?[a-z0-9-]+\.[a-z0-9][a-z0-9.:-]*$")
FLOATING = re.compile(r"latest|default|\*", re.I)


@dataclass(frozen=True)
class AgentPin:
    agent: str
    day: int
    model_id: str
    runtime_name: str
    built: bool


@dataclass(frozen=True)
class Pins:
    agents: dict[str, AgentPin]
    judge_model_id: str
    judge_max_tokens: int
    judge_temperature: float
    embeddings_model_id: str

    def model_for(self, agent: str) -> str:
        return self.agents[agent].model_id

    def runtime_agents(self) -> dict[str, str]:
        """runtime name -> agent, for the agents that have a runtime today."""
        return {p.runtime_name: a for a, p in self.agents.items() if p.built}


def check_model_id(model_id: str) -> list[str]:
    problems = []
    if not MODEL_ID.match(model_id or ""):
        problems.append(f"{model_id!r} is not a Bedrock model or inference profile ID")
    if FLOATING.search(model_id or ""):
        problems.append(f"{model_id!r} floats: pin an exact model version")
    return problems


def load(path: Path = MODELS_FILE, overrides: dict[str, str] | None = None) -> Pins:
    raw = json.loads(Path(path).read_text())
    agents = {}
    for name, a in raw["agents"].items():
        model_id = (overrides or {}).get(name, a["model_id"])
        agents[name] = AgentPin(name, int(a["day"]), model_id, a["runtime_name"], bool(a["built"]))
    unknown = set(overrides or {}) - set(agents)
    if unknown:
        raise ValueError(f"no such agent: {sorted(unknown)}")
    pins = Pins(agents, raw["judge"]["model_id"], int(raw["judge"]["max_tokens"]),
                float(raw["judge"]["temperature"]), raw["embeddings"]["model_id"])
    problems = [p for m in [*(a.model_id for a in agents.values()), pins.judge_model_id, pins.embeddings_model_id]
                for p in check_model_id(m)]
    if problems:
        raise ValueError("; ".join(problems))
    return pins


def load_gate(path: Path = GATE_FILE) -> dict:
    g = json.loads(Path(path).read_text())
    for k in ("min_pass_rate", "min_pass_rate_per_agent"):
        if not 0 < float(g[k]) <= 1:
            raise ValueError(f"{k} must be in (0, 1]")
    return g


def prompt_fingerprint(agent: str, pins: Pins) -> str:
    """The prompt the recordings were made with. Built agents hash their real system prompt; an
    agent whose day has not landed yet is an interface, fingerprinted by its day."""
    pin = pins.agents[agent]
    if agent == "delay_impact":
        from truemargin.logistics.delay_draft import SYSTEM_PROMPT
        return "sha256:" + hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:16]
    if agent == "triage":
        from truemargin.triage.agent_contract import SYSTEM_PROMPT
        return "sha256:" + hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:16]
    if agent == "supplier_comms":
        from truemargin.comms.agent_contract import SYSTEM_PROMPT
        return "sha256:" + hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:16]
    return f"interface:day{pin.day:02d}"
