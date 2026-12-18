"""Day 30's evidence pack for the running example, from fixtures: the decision log chained with
module 5's own chain_hash (as db/triage_repo.append writes it), day 26's payments, day 28's costs,
day 29's switch history, day 27's pins and gate, and the December close."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone

from tests.conftest import ROOT, load_json
from tests.support import close_example
from truemargin.evals import cases, gate
from truemargin.evals import models as pins
from truemargin.evidence import chain, close, pack
from truemargin.ops import cost
from truemargin.triage import decision_record

LOG = load_json("evidence/decision_log.json")
SWITCH = load_json("appconfig/agent_switch_history.json")
GENERATED = datetime(2027, 1, 1, 7, 0, tzinfo=timezone.utc)


def records() -> list[dict]:
    """The rows as ops.decision_record holds them: id order, each hash chained on the one before."""
    out, prev = [], decision_record.GENESIS
    for n, r in enumerate(LOG["records"], start=1):
        body = copy.deepcopy(r["body"])
        row = {"id": n, "exception_id": r["exception_id"], "kind": r["kind"], "actor": r["actor"],
               "actor_kind": r["actor_kind"], "body": body, "evidence": list(r["evidence"]), "prev_hash": prev,
               "created_at": r["created_at"], "exception_type": LOG["exceptions"][str(r["exception_id"])]["type"]}
        row["hash"] = h = decision_record.chain_hash(prev, decision_record.sealed_row(row))
        out.append(row)
        prev = h
    return out


def stop_history() -> list[dict]:
    versions = {int(k): v["Content"] for k, v in SWITCH["hosted_versions"].items()}
    return pack.stop_history(SWITCH["list_deployments"]["Items"], versions)


def policies() -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((ROOT / "policies").glob("*")) if p.is_file()}


def costs() -> list[dict]:
    u = load_json("ops/usage_shipments.json")
    models = json.loads((ROOT / "config" / "models.json").read_text())
    usage = (cost.usage_from_spans(u["spans"], runtime_models=cost.agent_models(models))
             + cost.usage_from_runtime_logs(u["runtime_usage"], u["spans"]) + cost.usage_from_counts(u["counts"]))
    out = cost.cost_per_shipment(usage, cost.load_prices(), {k: v["shipment_ref"] for k, v in u["exceptions"].items()})
    return [c.as_dict() | {"pricesFile": "config/prices.json"} for _, c in sorted(out.items())]


def payments() -> dict:
    return {"requests": [{"run": p.run_ref, "source": p.source_ref, "payee": p.payee,
                          "amount": str(p.amount.as_decimal()), "currency": p.amount.currency, "status": p.status,
                          "approved": p.approved_on, "released": p.released_on}
                         for p in close_example.payments(close_example.DEC)]}


def eval_report() -> dict:
    return gate.run(cases.load(cases.CASES_DIR), pins.load(), pins.load_gate()).as_dict()


def close_report(rs: list[dict], anchor: chain.Anchor | None = None) -> dict:
    checked = chain.verify(rs, anchor).as_dict()
    return close.run(close_example.inputs(close_example.DEC, chain=checked)).as_dict()


def inputs(rs: list[dict] | None = None, anchor: chain.Anchor | None = None) -> pack.Inputs:
    rs = records() if rs is None else rs
    return pack.Inputs(month="2026-12", generated_at=GENERATED, records=rs, close=close_report(rs, anchor),
                       policies=policies(), stop_history=stop_history(),
                       models=json.loads((ROOT / "config" / "models.json").read_text()), eval_report=eval_report(),
                       costs=costs(), payments=payments(), previous_anchor=anchor)
