"""What the daily KPI Lambda puts on the dashboard: every metric it publishes is one the CDK
dashboard and alarms name (report.METRICS), and the planted problems show up as numbers."""
from datetime import datetime, timezone
from decimal import Decimal

from tests.unit.test_ops_cost import costs
from tests.unit.test_ops_kpis import H, NOW, SHP_1042, history_costs, movements, suppliers
from truemargin.ops import kpis, report

D = Decimal
NOV_1 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def snapshot(at=NOW):
    days = {s["shipment_ref"]: kpis.days_between(datetime.fromisoformat(s["loaded_at"]),
                                                 datetime.fromisoformat(s["discharged_at"])) for s in H["shipments"]}
    days["SHP-1042"] = D("31.4")
    return report.Snapshot(
        at=at, landed=[kpis.landed_cost_pct(c) for c in history_costs()] + [kpis.landed_cost_pct(SHP_1042)],
        days=days, lane_median=kpis.lane_median(days.values()), latest_discharged="SHP-1042",
        suppliers=suppliers(), auto=kpis.auto_resolve(H["exceptions"], NOV_1, NOW),
        periods=kpis.margin_by_period(movements()), costs=costs())


def test_every_metric_published_is_declared_with_its_unit():
    data = report.metric_data(snapshot())
    assert {d["MetricName"] for d in data} <= set(report.METRICS)
    for d in data:
        m = report.METRICS[d["MetricName"]]
        assert d["Unit"] == m.unit and d["Timestamp"] == NOW and isinstance(d["Value"], float)
        assert [x["Name"] for x in d.get("Dimensions", [])] == list(m.dims)


def test_the_planted_problems_are_on_the_dashboard():
    v = report.metric_values(snapshot())
    assert v[("LandedCostJumpMax", ())] == D("8.13")                 # SHP-1040's freight bill
    assert v[("DaysOverLaneMax", ())] == D("11.3")                   # SHP-1039 via Colombo
    assert v[("DaysOnWater", ())] == D("31.4")
    assert v[("RepeatExceptionTypes", ())] == 1                      # DGBW carton maths
    assert v[("ExceptionsPerShipment", (("Supplier", "DGBW"),))] == suppliers()["DGBW"].per_shipment
    assert ("ExceptionsPerShipment", (("Supplier", kpis.UNASSIGNED),)) not in v
    assert v[("FleetCapUsedPct", ())] == D("92.00")                  # 24 November
    assert v[("AutoResolveRate", ())] == D("38.10")
    assert v[("CostPerShipmentMaxUsd", ())] == D("0.8850")           # SHP-1042
    assert v[("CostPerShipmentUsd", ())] == ((D("0.8850") + D("0.4947")) / 2).quantize(D("0.0001"))
    assert v[("AgentCostUnattributedUsd", ())] == D("0.0044")        # the console test run


def test_margin_moved_is_this_months_and_absent_when_the_month_has_no_orders():
    assert ("MarginMovedPct", ()) not in report.metric_values(snapshot())
    nov = report.metric_values(snapshot(at=datetime(2026, 11, 30, 22, tzinfo=timezone.utc)))
    assert nov[("MarginMovedPct", ())] == D("-4.36")


def test_one_log_line_per_shipment_names_the_costliest_exception():
    lines = {x["shipmentRef"]: x for x in report.shipment_lines(snapshot())}
    assert set(lines) == {"SHP-1037", "SHP-1038", "SHP-1039", "SHP-1040", "SHP-1041", "SHP-1042"}
    assert all(x["kind"] == report.LOG_KIND for x in lines.values())
    s42 = lines["SHP-1042"]
    assert (s42["landedCostNowPct"], s42["landedCostJumpPoints"], s42["costsFinal"]) == ("50.94", "1.56", True)
    assert s42["runCostUsd"] == "0.8850" and s42["costliestException"] == "101"
    assert lines["SHP-1040"]["landedCostGrade"] == "unhealthy"
    assert lines["SHP-1039"]["daysGrade"] == "unhealthy" and s42["daysGrade"] == "healthy"
    assert lines["SHP-1037"]["runCostUsd"] is None                   # before agents ran
