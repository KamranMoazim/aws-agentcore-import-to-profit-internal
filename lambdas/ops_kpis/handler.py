"""Daily, after New York closes: compute the ops KPIs and the run cost per shipment, store the
cost run, publish CloudWatch metrics (TrueMargin/Ops) and log one JSON line per shipment for the
dashboard's Logs Insights table.

Once a day, because the numbers move when a bill, a milestone or a decision lands, and each run
wakes Aurora from 0 ACU. The daily fleet cap is enforced in the resolve tool's own code (day 23);
the FleetCapUsedPct alarm here is the after-the-fact review of how close a day came.

Usage for the cost run: spans from aws/spans (Transaction Search) and Runtime usage logs, both
read with Logs Insights. Counts with no span (BDA pages, Step Functions transitions, Data API
requests) come from `counts_source`, which is empty until the workflows record them; the tests
pass the running example's hand-written counts.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import ops_kpi_repo
from truemargin.exceptions import aging
from truemargin.ops import cost, kpis, report

_db = None
_cw = None
MODELS_FILE = Path(__file__).resolve().parents[2] / "config" / "models.json"   # in the repo; CDK passes env
VIEW_DAYS = 120          # shipments loaded on board this recently are "in view"
LANE_DAYS = 365          # the lane median uses a year of voyages
EXCEPTION_DAYS = 90
AUTO_DAYS = 30


def database():
    global _db
    if _db is None:
        from db.runtime import data_api_from_env
        _db = data_api_from_env()
    return _db


def cloudwatch():
    global _cw
    if _cw is None:
        import boto3
        _cw = boto3.client("cloudwatch")
    return _cw


def recent_shipments(db, since: datetime) -> list[str]:
    return [r["shipment_ref"] for r in db.execute("""
        SELECT l.shipment_ref, min(e.entry_date) AS loaded_on
        FROM ledger.journal_entry e JOIN ledger.journal_line l ON l.entry_id = e.id
        WHERE e.source = 'Loaded On Board' AND l.shipment_ref IS NOT NULL AND e.entry_date >= :since
        GROUP BY l.shipment_ref ORDER BY min(e.entry_date), l.shipment_ref""", {"since": since.date()})]


def usage_for(now: datetime, *, spans_client=None, counts: list[dict] | None = None) -> list[cost.Usage]:
    models = (json.loads(os.environ["RUNTIME_MODELS"]) if os.environ.get("RUNTIME_MODELS")
              else cost.agent_models(json.loads(MODELS_FILE.read_text())))
    spans, runtime = [], []
    if spans_client is not None:
        start = now - timedelta(days=VIEW_DAYS)
        spans = spans_client.spans(start, now, os.environ.get("SPANS_LOG_GROUP", "aws/spans"))
        if os.environ.get("USAGE_LOG_GROUP"):
            runtime = spans_client.runtime_usage(os.environ["USAGE_LOG_GROUP"], start, now)
    policy = os.environ.get("POLICY_ENFORCED", "true") == "true"
    return (cost.usage_from_spans(spans, runtime_models=models, policy_enforced=policy)
            + cost.usage_from_runtime_logs(runtime, spans) + cost.usage_from_counts(counts or []))


def snapshot(db, now: datetime, usage: list[cost.Usage], prices: cost.Prices) -> report.Snapshot:
    s = report.Snapshot(now)
    for ref in recent_shipments(db, now - timedelta(days=VIEW_DAYS)):
        c = ops_kpi_repo.landed_costs(db, ref)
        if c.fob_minor > 0:
            s.landed.append(kpis.landed_cost_pct(c))
    lane, latest = [], None
    for ref in recent_shipments(db, now - timedelta(days=LANE_DAYS)):
        vs = ops_kpi_repo.voyages(db, ref)
        if not vs:
            continue
        days = kpis.shipment_days(vs)
        s.days[ref] = days
        if days is not None:
            lane.append(days)
            off = max(v.discharged_at for v in vs if v.discharged_at)
            if latest is None or off > latest[0]:
                latest = (off, ref)
    s.lane_median = kpis.lane_median(lane)
    s.latest_discharged = latest[1] if latest else None
    rows = ops_kpi_repo.exception_rows(db)
    recent = [r for r in rows if aging.as_utc(r["raised_at"]) >= now - timedelta(days=EXCEPTION_DAYS)]
    s.suppliers = kpis.exceptions_by_supplier(recent, now, shipments_of=ops_kpi_repo.shipments_by_supplier(db))
    s.auto = kpis.auto_resolve(rows, now - timedelta(days=AUTO_DAYS), now)
    moves, latest_kind = ops_kpi_repo.order_movements(db)
    s.periods = kpis.margin_by_period(moves, latest_kind=latest_kind)
    s.costs = cost.cost_per_shipment(usage, prices, {str(r["id"]): r["shipment_ref"] for r in rows if r["shipment_ref"]})
    return s


def handler(event=None, _context=None, *, db=None, cw=None, spans_client=..., counts=None, now=None):
    db = db or database()
    now = now or datetime.now(timezone.utc)
    if spans_client is ...:
        spans_client = None
        if os.environ.get("READ_SPANS", "false") == "true":
            from integrations.cloudwatch_spans import SpansClient
            spans_client = SpansClient()
    prices = (cost.prices_from(json.loads(os.environ["PRICES_JSON"])) if os.environ.get("PRICES_JSON")
              else cost.load_prices())
    usage = usage_for(now, spans_client=spans_client, counts=counts)
    s = snapshot(db, now, usage, prices)
    run_id = ops_kpi_repo.record_cost_run(db, s.costs, prices_version=prices.version, usage_records=len(usage),
                                          computed_at=now, source="aws/spans" if spans_client else "recorded")
    data = report.metric_data(s)
    (cw or cloudwatch()).put_metric_data(Namespace=os.environ.get("METRIC_NAMESPACE", report.NAMESPACE),
                                         MetricData=data)
    lines = report.shipment_lines(s)
    for line in lines:
        print(json.dumps(line))               # one event per shipment: the dashboard's table reads these
    return {"costRunId": run_id, "metrics": len(data), "shipments": len(lines)}
