"""One daily snapshot of the KPIs, turned into CloudWatch metrics and per-shipment log lines.

METRICS is the single list of metric names: the Lambda publishes exactly these, and the CDK
dashboard and alarms (truemargin_stack/ops_dashboard.py) are built from the same list, so a
renamed metric can't leave a widget looking at nothing.

The metrics carry no shipment dimension. Each shipment would be a new custom metric for as
long as it is published, so the per-shipment view is a Logs Insights table over the lines
`shipment_lines` writes instead (one JSON line per shipment per day, in the Lambda's log group).
Supplier is the one dimension, and it is bounded by the supplier master.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from truemargin.ops import cost, kpis

NAMESPACE = "TrueMargin/Ops"
LOG_KIND = "truemargin.ops.kpi"


@dataclass(frozen=True)
class Metric:
    name: str
    unit: str                    # CloudWatch unit
    label: str
    dims: tuple[str, ...] = ()


METRICS: dict[str, Metric] = {m.name: m for m in (
    Metric("LandedCostPct", "Percent", "Landed cost as % of FOB (shipments in view)"),
    Metric("LandedCostJumpMax", "None", "Largest move from estimate to bills, points"),
    Metric("DaysOnWater", "None", "Days on water, latest discharged shipment"),
    Metric("DaysOverLaneMax", "None", "Most days over the lane median"),
    Metric("ExceptionsPerShipment", "None", "Exceptions per shipment", ("Supplier",)),
    Metric("RepeatExceptionTypes", "Count", "Supplier x type repeats on 3+ shipments"),
    Metric("OpenExceptionsOver7Days", "Count", "Open exceptions older than 7 business days"),
    Metric("AutoResolveRate", "Percent", "Auto-resolved share of decided exceptions, 30 days"),
    Metric("FleetCapUsedPct", "Percent", "Share of the $1,000 daily fleet cap used, peak day in 30 days"),
    Metric("MarginMovedPct", "Percent", "Contribution moved by cost true-ups, month to date"),
    Metric("CostPerShipmentUsd", "None", "Run cost per shipment, USD (latest cost run)"),
    Metric("CostPerShipmentMaxUsd", "None", "Most expensive shipment to run, USD"),
    Metric("AgentCostUnattributedUsd", "None", "Agent spend with no shipment or exception, USD"),
)}


@dataclass
class Snapshot:
    at: datetime
    landed: list[kpis.LandedCostPct] = field(default_factory=list)
    days: dict[str, Decimal | None] = field(default_factory=dict)          # shipment -> days on water
    lane_median: Decimal | None = None
    latest_discharged: str | None = None
    suppliers: dict[str, kpis.SupplierExceptions] = field(default_factory=dict)
    auto: kpis.AutoResolve | None = None
    periods: list[kpis.PeriodMovement] = field(default_factory=list)
    costs: dict[str, cost.ShipmentCost] = field(default_factory=dict)


def _d(v) -> float:
    """CloudWatch takes a double. Values are rounded Decimals first, so the float is exact enough
    to show; nothing reads money back from a metric."""
    return float(v)


def metric_values(s: Snapshot) -> dict[tuple[str, tuple], Decimal]:
    out: dict[tuple[str, tuple], Decimal] = {}
    if s.landed:
        out[("LandedCostPct", ())] = (sum(x.now_pct for x in s.landed) / len(s.landed)).quantize(kpis.CENT)
        out[("LandedCostJumpMax", ())] = max(abs(x.jump_points) for x in s.landed)
    if s.latest_discharged and s.days.get(s.latest_discharged) is not None:
        out[("DaysOnWater", ())] = s.days[s.latest_discharged]
    if s.lane_median is not None:
        over = [d - s.lane_median for d in s.days.values() if d is not None]
        if over:
            out[("DaysOverLaneMax", ())] = max(over)
    for sup, x in s.suppliers.items():
        if sup != kpis.UNASSIGNED:
            out[("ExceptionsPerShipment", (("Supplier", sup),))] = x.per_shipment
    out[("RepeatExceptionTypes", ())] = Decimal(sum(1 for x in s.suppliers.values() for n in x.repeats.values()
                                                if n >= kpis.REPEAT_SHIPMENTS))
    out[("OpenExceptionsOver7Days", ())] = Decimal(sum(x.open_by_age.get("over_7_days", 0)
                                                   for x in s.suppliers.values()))
    if s.auto is not None:
        if s.auto.rate_pct is not None:
            out[("AutoResolveRate", ())] = s.auto.rate_pct
        out[("FleetCapUsedPct", ())] = s.auto.peak_day[1] if s.auto.peak_day else Decimal(0)
    month = f"{s.at:%Y-%m}"
    cur = [p for p in s.periods if p.period == month and p.moved_pct is not None]
    if cur:
        out[("MarginMovedPct", ())] = cur[0].moved_pct
    shipped = [c for k, c in s.costs.items() if k != cost.UNATTRIBUTED]
    if shipped:
        out[("CostPerShipmentUsd", ())] = (sum(c.usd for c in shipped) / len(shipped)).quantize(Decimal("0.0001"))
        out[("CostPerShipmentMaxUsd", ())] = max(c.usd for c in shipped)
    un = s.costs.get(cost.UNATTRIBUTED)
    out[("AgentCostUnattributedUsd", ())] = un.usd if un else Decimal(0)
    return out


def metric_data(s: Snapshot) -> list[dict]:
    """PutMetricData's MetricData list."""
    data = []
    for (name, dims), value in sorted(metric_values(s).items()):
        m = METRICS[name]
        item = {"MetricName": name, "Value": _d(value), "Unit": m.unit, "Timestamp": s.at}
        if dims:
            item["Dimensions"] = [{"Name": k, "Value": v} for k, v in dims]
        data.append(item)
    return data


def shipment_lines(s: Snapshot) -> list[dict]:
    """One JSON log line per shipment, for the dashboard's Logs Insights table."""
    lines = []
    refs = sorted({x.shipment_ref for x in s.landed} | set(s.days) | (set(s.costs) - {cost.UNATTRIBUTED}))
    landed = {x.shipment_ref: x for x in s.landed}
    for ref in refs:
        lc, c, d = landed.get(ref), s.costs.get(ref), s.days.get(ref)
        lines.append({
            "kind": LOG_KIND, "shipmentRef": ref,
            "landedCostEstimatePct": str(lc.estimated_pct) if lc else None,
            "landedCostNowPct": str(lc.now_pct) if lc else None,
            "landedCostJumpPoints": str(lc.jump_points) if lc else None,
            "costsFinal": lc.final if lc else None,
            "landedCostGrade": lc.grade if lc else None,
            "daysOnWater": str(d) if d is not None else None,
            "daysGrade": kpis.grade("days_over_lane_median", d - s.lane_median)
            if d is not None and s.lane_median is not None else "unknown",
            "runCostUsd": str(c.usd) if c else None,
            "agentCostUsd": str((Decimal(c.agent_micro) / cost.MILLION).quantize(Decimal("0.0001"))) if c else None,
            "costliestException": max(c.by_exception, key=lambda e: (c.by_exception[e], e)) if c and c.by_exception else None,
        })
    return lines
