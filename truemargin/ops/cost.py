"""What one container costs to run through the system, from recorded usage.

Usage comes from three places:

    spans (aws/spans)        model tokens per call, tool calls through the Gateway, Policy
                             decisions on those calls; tagged by trace with a shipment or an
                             exception (truemargin/ops/telemetry.py)
    runtime usage logs       AgentCore Runtime's USAGE_LOGS: vCPU-hours and GB-hours per session
    counts                   per shipment: Bedrock Data Automation pages, Step Functions state
                             transitions, Data API requests

An exception's usage goes to its shipment (ops.exception.shipment_ref, or the shipment its PO
sailed on). Usage nobody can place goes to UNATTRIBUTED, which the dashboard shows: a cost that
disappears from the per-shipment view is still on the bill.

Money is exact Decimal micro-dollars until the end. Each shipment's components are rounded
half-even to whole micro-dollars, and the total is the sum of the rounded components, so a
dashboard row always adds up.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Iterable, Mapping

from truemargin.ops import telemetry as t

PRICES_FILE = Path(__file__).resolve().parents[2] / "config" / "prices.json"
MILLION = Decimal(1_000_000)

COMPONENTS = ("model_input", "model_output", "runtime_cpu", "runtime_memory", "gateway", "policy",
              "bda", "step_functions", "data_api")
UNIT_OF = {"runtime_cpu": "runtime_vcpu_hour", "runtime_memory": "runtime_gb_hour", "gateway": "gateway_call",
           "policy": "policy_decision", "bda": "bda_page", "step_functions": "sfn_transition",
           "data_api": "data_api_request"}
UNATTRIBUTED = "(unattributed)"


class UnknownPrice(KeyError):
    pass


@dataclass(frozen=True)
class Prices:
    version: str
    models: Mapping[str, tuple[Decimal, Decimal]]    # model id -> (USD per 1M input, per 1M output)
    units: Mapping[str, Decimal]                     # unit -> USD per unit

    def micro(self, component: str, quantity: Decimal, model_id: str | None = None) -> Decimal:
        """Exact micro-dollars for a quantity of one component."""
        if component in ("model_input", "model_output"):
            if model_id not in self.models:
                raise UnknownPrice(f"no price for model {model_id!r}: add it to config/prices.json")
            per_m = self.models[model_id][0 if component == "model_input" else 1]
            return quantity * per_m                  # USD per 1M tokens == micro-dollars per token
        unit = UNIT_OF[component]
        if unit not in self.units:
            raise UnknownPrice(f"no price for {unit}")
        return quantity * self.units[unit] * MILLION


def prices_from(d: Mapping) -> Prices:
    return Prices(d["version"],
                  {m: (Decimal(p["input_per_million"]), Decimal(p["output_per_million"])) for m, p in d["models"].items()},
                  {u: Decimal(p["usd"]) for u, p in d["units"].items()})


def load_prices(path: Path = PRICES_FILE) -> Prices:
    return prices_from(json.loads(path.read_text()))


def compact_prices(path: Path = PRICES_FILE) -> str:
    """The price file without its notes, small enough for a Lambda environment variable (the
    Lambda bundle carries code, not config/)."""
    d = json.loads(path.read_text())
    return json.dumps({"version": d["version"],
                       "models": {m: {k: p[k] for k in ("input_per_million", "output_per_million")}
                                  for m, p in d["models"].items()},
                       "units": {u: {"usd": p["usd"]} for u, p in d["units"].items()}},
                      separators=(",", ":"), sort_keys=True)


def agent_models(models_json: Mapping) -> dict[str, str]:
    """config/models.json -> {runtime name: model id}, to price a span that doesn't name its model."""
    return {a["runtime_name"]: a["model_id"] for a in models_json["agents"].values()}


@dataclass(frozen=True)
class Usage:
    component: str
    quantity: Decimal
    shipment_ref: str | None = None
    exception_id: str | None = None
    model_id: str | None = None
    source: str = ""


def _int_attr(a: Mapping, key: str) -> int:
    v = a.get(key)
    return int(v) if v not in (None, "") else 0


def usage_from_spans(spans: list[Mapping], *, runtime_models: Mapping[str, str] | None = None,
                     policy_enforced: bool = True) -> list[Usage]:
    """Model tokens come from each model call's `chat` span. Strands also sums them on the agent's
    `invoke_agent` span; that sum is used only for a trace with no chat spans, so nothing is
    counted twice. Every tool call is one Gateway call and, with Policy on the Gateway, one
    Policy decision."""
    tags = t.tags_by_trace(spans)
    by_trace: dict[str, list[Mapping]] = defaultdict(list)
    for s in spans:
        by_trace[str(s.get("traceId", ""))].append(s)
    out: list[Usage] = []
    for tid, ss in by_trace.items():
        tag = tags[tid]
        runtime = (tag.service or "").split(".", 1)[0]
        default_model = (runtime_models or {}).get(runtime)
        chats = [s for s in ss if t.attrs(s).get(t.OPERATION_ATTR) == "chat"
                 and (t.INPUT_TOKENS_ATTR in t.attrs(s) or t.OUTPUT_TOKENS_ATTR in t.attrs(s))]
        token_spans = chats or [s for s in ss if t.attrs(s).get(t.OPERATION_ATTR) == "invoke_agent"]
        for s in token_spans:
            a = t.attrs(s)
            model = a.get(t.MODEL_ATTR) or default_model
            for comp, attr in (("model_input", t.INPUT_TOKENS_ATTR), ("model_output", t.OUTPUT_TOKENS_ATTR)):
                n = _int_attr(a, attr)
                if n:
                    out.append(Usage(comp, Decimal(n), tag.shipment_ref, tag.exception_id, model,
                                     f"span:{tid}/{s.get('spanId')}"))
        tools = [s for s in ss if t.attrs(s).get(t.OPERATION_ATTR) == "execute_tool"
                 or str(s.get("name", "")).startswith("execute_tool ")]
        if tools:
            out.append(Usage("gateway", Decimal(len(tools)), tag.shipment_ref, tag.exception_id, None, f"trace:{tid}"))
            if policy_enforced:
                out.append(Usage("policy", Decimal(len(tools)), tag.shipment_ref, tag.exception_id, None,
                                 f"trace:{tid}"))
    return out


RUNTIME_CPU_FIELD = "agent.runtime.vcpu.hours.used"
RUNTIME_MEMORY_FIELD = "agent.runtime.memory.gb_hours.used"


def usage_from_runtime_logs(records: Iterable[Mapping], spans: list[Mapping]) -> list[Usage]:
    """AgentCore Runtime USAGE_LOGS, placed through the session's trace tags."""
    by_session = {tag.session_id: tag for tag in t.tags_by_trace(spans).values() if tag.session_id}
    out = []
    for r in records:
        sid = r.get("session.id")
        tag = by_session.get(sid)
        ship, exc = (tag.shipment_ref, tag.exception_id) if tag else (None, None)
        for comp, f in (("runtime_cpu", RUNTIME_CPU_FIELD), ("runtime_memory", RUNTIME_MEMORY_FIELD)):
            if r.get(f) not in (None, ""):
                out.append(Usage(comp, Decimal(str(r[f])), ship, exc, None, f"usage:{sid}"))
    return out


def usage_from_counts(rows: Iterable[Mapping]) -> list[Usage]:
    """{"shipment_ref", "component", "quantity", "source"} rows (BDA pages, transitions, requests)."""
    out = []
    for r in rows:
        if r["component"] not in COMPONENTS or r["component"].startswith("model_"):
            raise ValueError(f"not a counted component: {r['component']}")
        q = Decimal(str(r["quantity"]))
        if q < 0:
            raise ValueError("a usage count can't be negative")
        out.append(Usage(r["component"], q, r.get("shipment_ref"), r.get("exception_id"), None, r.get("source", "")))
    return out


@dataclass
class ShipmentCost:
    shipment_ref: str
    micro: dict[str, int] = field(default_factory=dict)
    quantities: dict[str, Decimal] = field(default_factory=dict)
    by_exception: dict[str, int] = field(default_factory=dict)
    exact_micro: Decimal = Decimal(0)

    @property
    def total_micro(self) -> int:
        return sum(self.micro.values())

    @property
    def usd(self) -> Decimal:
        return (Decimal(self.total_micro) / MILLION).quantize(Decimal("0.0001"), ROUND_HALF_EVEN)

    @property
    def agent_micro(self) -> int:
        return sum(v for k, v in self.micro.items() if k in ("model_input", "model_output", "runtime_cpu",
                                                              "runtime_memory", "gateway", "policy"))

    def as_dict(self) -> dict:
        return {"shipmentRef": self.shipment_ref, "totalMicroUsd": self.total_micro, "usd": str(self.usd),
                "agentMicroUsd": self.agent_micro, "components": dict(sorted(self.micro.items())),
                "quantities": {k: str(v) for k, v in sorted(self.quantities.items())},
                "byException": dict(sorted(self.by_exception.items()))}


def place(u: Usage, exception_shipment: Mapping[str, str]) -> str:
    if u.shipment_ref:
        return u.shipment_ref
    if u.exception_id is not None and str(u.exception_id) in exception_shipment:
        return exception_shipment[str(u.exception_id)]
    return UNATTRIBUTED


def round_micro(x: Decimal) -> int:
    return int(x.quantize(Decimal(1), ROUND_HALF_EVEN))


def cost_per_shipment(usage: Iterable[Usage], prices: Prices,
                      exception_shipment: Mapping[str, str] | None = None) -> dict[str, ShipmentCost]:
    exact: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    qty: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    exc: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for u in usage:
        where = place(u, exception_shipment or {})
        m = prices.micro(u.component, u.quantity, u.model_id)
        exact[where][u.component] += m
        qty[where][u.component] += u.quantity
        if u.exception_id is not None:
            exc[where][str(u.exception_id)] += m
    out = {}
    for ship in sorted(exact):
        out[ship] = ShipmentCost(ship, {c: round_micro(v) for c, v in exact[ship].items()}, dict(qty[ship]),
                                 {e: round_micro(v) for e, v in exc[ship].items()}, sum(exact[ship].values()))
    return out
