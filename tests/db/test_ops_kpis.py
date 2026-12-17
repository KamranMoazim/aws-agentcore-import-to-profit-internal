"""Day 28 on a real Postgres: SHP-1042's KPIs read from the tables days 6, 16-19 and 21 fill,
and the daily KPI Lambda end to end (CloudWatch faked, spans from the hand-written usage fixture).

The running example goes through the real paths: the ledger events through the posting and
sales Lambdas (day 19's whole month), the Terminal49 webhooks through day 6's webhook Lambda,
the exceptions through day 21's repository and lifecycle. One shortcut: the auto-resolved
row is inserted as day 23 leaves it (resolved_by system:decision-rights), without its decision
record, which this KPI does not read.
"""
import copy
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from db import exceptions_repo, fx_repo, ops_kpi_repo, tracking_repo
from db.executor import DatabaseError
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import booked  # noqa: F401  (fixture)
from tests.db.test_sales import december_until_the_bill, received, the_bill, the_whole_month
from tests.db.test_tracking import BOX, HBL, MBL, FakeSfn, deliver
from tests.support.fx import example_rates
from truemargin.exceptions import lifecycle
from truemargin.ops import cost, kpis, report

pytest.importorskip("psycopg")

D = Decimal
NOW = datetime(2026, 12, 31, 22, 0, tzinfo=timezone.utc)
AP = lifecycle.Actor("person:ap", "person", ("ap_clerk",))
CONTROLLER = lifecycle.Actor("person:controller", "person", ("controller",))


@pytest.fixture()
def lams(booked, monkeypatch):
    import lambdas.posting.handler as p
    import lambdas.sales.handler as s
    fx_repo.store(booked, example_rates())
    monkeypatch.setattr(p, "_db", booked)
    monkeypatch.setattr(s, "_db", booked)
    return p.handler, s.handler


@pytest.fixture()
def journey(booked):
    db = booked
    tracking_repo.record_bills(db, "SHP-1042", carrier_scac="ONEY", mbl=MBL, hbl=HBL, vessel="MERIDIAN HARMONY",
                               voyage="071E", isf_filed_at=None, eta=None)
    tracking_repo.add_container(db, "SHP-1042", BOX)
    sfn = FakeSfn()
    for name in load_json("terminal49/webhooks/sequence.json")["received_in_order"]:
        assert deliver(db, sfn, name)[0] == 200
    return db


def raise_running_example(db) -> dict[str, int]:
    """SHP-1042's exceptions as tests/fixtures/ops/history.json has them (keys rx:*). The lamps
    exception is raised against its PO only, so its shipment comes through the PO."""
    ids = {}
    for r in load_json("ops/history.json")["exceptions"]:
        if not r["exception_key"].startswith("rx:"):
            continue
        ship = None if r["type"] == "invoice_vs_packing_list" else r["shipment_ref"]
        amount = r["amount_usd_minor"]
        ids[r["type"]], _ = exceptions_repo.raise_exception(
            db, key=r["exception_key"], type=r["type"], title=r["type"], supplier_code=r["supplier_code"],
            po_number=r["po_number"], shipment_ref=ship, amount_minor=amount, currency="USD" if amount else None,
            now=datetime.fromisoformat(r["raised_at"]))
    act = exceptions_repo.act
    at = datetime.fromisoformat
    act(db, ids["packing_list_errors"], lifecycle.Event("resolve", "reissued", "supplier_reissued",
                                                       {"document_ref": "PL-BW2026-1107-R1"}),
        lifecycle.Actor("person:ops", "person", ("ops",)), at("2026-10-27T15:00:00+00:00"))
    act(db, ids["vendor_bank_change"], lifecycle.Event("resolve", "not our supplier's bank", "rejected_as_fraud",
                                                      {"reported_to": "bank fraud desk"}), CONTROLLER,
        at("2026-10-21T15:00:00+00:00"))
    act(db, ids["duty_vs_estimate"], lifecycle.Event("resolve", "27.73 over", "accepted_variance",
                                                    {"amount_minor": 2773, "currency": "USD"}), CONTROLLER,
        at("2026-11-30T16:00:00+00:00"))
    fid = ids["freight_vs_accrual"]
    for day in (29, 30):                            # trued up, reopened by the controller, twice
        act(db, fid, lifecycle.Event("resolve", "trued up", "accrual_trued_up", {"journal_ref": f"JE-{day}"}), AP,
            at(f"2026-12-{day}T15:00:00+00:00"))
        act(db, fid, lifecycle.Event("reopen", "the chassis split is still on the bill"), CONTROLLER,
            at(f"2026-12-{day}T18:00:00+00:00"))
    return ids


def auto_resolved_stand_in(db, amount: int) -> None:
    """As day 23 leaves an exception it settled inside the decision rights."""
    db.execute("""INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, supplier_code,
                      po_number, amount_minor, currency, raised_by, raised_at, resolved_at, resolved_by, resolution)
                  VALUES ('stand-in:price:PO-1043', 'match.price', 'matching', 'resolved', 'ap_clerk', 'price',
                      'DGBW', 'PO-1043', :a, 'CNY', 'system:matching', '2026-12-04T14:00:00Z', '2026-12-04T14:05:00Z',
                      'system:decision-rights', 'accepted_variance')""", {"a": amount})


# ---------------------------------------------------------------- landed cost from the ledger

def test_landed_cost_from_the_ledger_before_and_after_the_freight_bill(lams):
    db = lams[0].__globals__["_db"]
    received(lams)
    before = ops_kpi_repo.shipment_costs(db, "SHP-1042")
    assert before.fob_minor == 2_003_627
    assert before.billed == {"duty_and_fees": 572_218} and not before.final
    lc = kpis.landed_cost_pct(before)
    assert (lc.estimated_pct, lc.now_pct) == (D("49.38"), D("49.52"))     # duty billed, freight still accrued
    the_bill(lams)
    after = ops_kpi_repo.shipment_costs(db, "SHP-1042")
    assert after.final and after.billed == {"freight": 448_500, "duty_and_fees": 572_218}
    lc = kpis.landed_cost_pct(after)
    assert (lc.estimated_pct, lc.now_pct, lc.jump_points) == (D("49.38"), D("50.94"), D("1.56"))


def test_a_shipment_with_nothing_posted_has_no_fob_value(booked):
    c = ops_kpi_repo.shipment_costs(booked, "SHP-1042")
    assert c.fob_minor == 0
    with pytest.raises(ValueError):
        kpis.landed_cost_pct(c)



def test_day_10s_costing_runs_win_over_the_ledger_when_they_exist(lams):
    """Day 10 landed while day 28 was built: its versioned runs are the landed cost when a shipment
    has them. The rows are written here with day 10's own amounts for SHP-1042, version 1 at
    departure and version 2 once both bills are in."""
    db = lams[0].__globals__["_db"]
    the_whole_month(lams)
    ledger = ops_kpi_repo.landed_costs(db, "SHP-1042")
    assert kpis.landed_cost_pct(ledger).now_pct == D("50.94")          # no runs yet: the ledger
    sid = db.execute("SELECT id FROM logistics.shipment WHERE shipment_ref = 'SHP-1042'")[0]["id"]
    for v, basis, fr, duty, fees in ((1, "estimate", 420_000, 540_000, 29_445), (2, "final", 448_500, 540_000, 32_218)):
        total = 2_003_627 + fr + duty + fees
        db.execute("""INSERT INTO costing.landed_cost_run (shipment_id, version, basis, reason, inputs_hash, goods_minor,
                          freight_minor, duty_minor, fees_minor, total_minor)
                      VALUES (:s, :v, :b, 'test', :h, 2003627, :f, :d, :e, :t)""",
                   {"s": sid, "v": v, "b": basis, "h": f"{v:064x}", "f": fr, "d": duty, "e": fees, "t": total})
    runs = ops_kpi_repo.landed_costs(db, "SHP-1042")
    assert runs.final and runs.estimated == {"freight": 420_000, "duty_and_fees": 569_445}
    lc = kpis.landed_cost_pct(runs)
    assert (lc.estimated_pct, lc.now_pct, lc.jump_points) == (D("49.38"), D("50.94"), D("1.56"))

# ---------------------------------------------------------------- days on water

def test_days_on_water_from_the_milestone_log(journey):
    [v] = ops_kpi_repo.voyages(journey, "SHP-1042")
    assert v.container == BOX and v.days == D("31.4") and v.transshipments == ("KRPUS",)
    assert v.loaded_at == datetime(2026, 11, 3, 6, 20, tzinfo=timezone.utc)


# ---------------------------------------------------------------- exceptions and margins

def test_exception_rows_carry_reopens_and_find_the_shipment_through_the_po(booked):
    raise_running_example(booked)
    rows = {r["type"]: r for r in ops_kpi_repo.exception_rows(booked)}
    assert rows["freight_vs_accrual"]["reopened"] == 2 and rows["freight_vs_accrual"]["status"] == "open"
    assert rows["invoice_vs_packing_list"]["shipment_ref"] == "SHP-1042"       # through PO-1042
    by = kpis.exceptions_by_supplier(rows.values(), NOW, shipments_of=ops_kpi_repo.shipments_by_supplier(booked))
    assert by["BWF"].reopened == 2 and by["FSLY"].open_by_age == {"over_7_days": 1}
    assert ops_kpi_repo.shipments_by_supplier(booked) == {"FSLY": {"SHP-1042"}, "DGBW": {"SHP-1042"}}


def test_a_yuan_amount_counts_against_the_cap_in_dollars(booked):
    fx_repo.store(booked, example_rates())
    rate = fx_repo.rate_on(booked, "CNY", datetime(2026, 12, 4).date())
    auto_resolved_stand_in(booked, 31_000)                     # 310.00 yuan
    [row] = [r for r in ops_kpi_repo.exception_rows(booked) if r["resolved_by"] == "system:decision-rights"]
    assert row["amount_usd_minor"] == int((D(31_000) / rate.rate).quantize(D(1)))
    a = kpis.auto_resolve([row], datetime(2026, 12, 1, tzinfo=timezone.utc), NOW)
    assert a.auto == 1 and a.cap_used_by_day == {datetime(2026, 12, 4).date(): row["amount_usd_minor"]}


def test_december_margins_moved_by_the_true_up_and_refunds_kept_apart(lams):
    db = lams[0].__globals__["_db"]
    the_whole_month(lams)
    moves, latest = ops_kpi_repo.order_movements(db)
    [dec] = kpis.margin_by_period(moves, latest_kind=latest)
    assert (dec.period, dec.orders, dec.estimated_minor, dec.moved_minor, dec.refunds_minor) == (
        "2026-12", 5, 43_243, -402, -6_900)
    assert dec.moved_pct == D("-0.93") and dec.still_estimated == 0


# ---------------------------------------------------------------- cost runs

def test_cost_runs_are_stored_and_never_changed(booked):
    u = load_json("ops/usage_shipments.json")
    c = cost.cost_per_shipment(cost.usage_from_spans(u["spans"]) + cost.usage_from_counts(u["counts"]),
                               cost.load_prices(), {k: v["shipment_ref"] for k, v in u["exceptions"].items()})
    run = ops_kpi_repo.record_cost_run(booked, c, prices_version="2026-12-17", usage_records=9, computed_at=NOW)
    latest = ops_kpi_repo.latest_costs(booked)
    assert latest["SHP-1042"]["totalMicroUsd"] == c["SHP-1042"].total_micro and latest["SHP-1042"]["runId"] == run
    assert latest[cost.UNATTRIBUTED]["totalMicroUsd"] == c[cost.UNATTRIBUTED].total_micro
    with pytest.raises(DatabaseError):
        booked.execute("UPDATE ops.shipment_cost SET micro_usd = 0")
    with pytest.raises(DatabaseError):
        booked.execute("DELETE FROM ops.cost_run")
    with pytest.raises(DatabaseError):
        booked.execute("""INSERT INTO ops.shipment_cost (run_id, shipment_ref, component, quantity, micro_usd)
                          VALUES (:r, 'shipment 1042', 'bda', 1, 1)""", {"r": run})


# ---------------------------------------------------------------- the Lambda, end to end

class FakeCloudWatch:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **kw):
        self.calls.append(kw)


class FakeSpans:
    """The usage fixture, with its exception ids swapped for the ids Postgres gave."""

    def __init__(self, ids: dict[str, int]):
        u = load_json("ops/usage_shipments.json")
        remap = {k: str(ids[v["type"]]) for k, v in u["exceptions"].items() if v["shipment_ref"] == "SHP-1042"}
        other = {s["traceId"] for s in u["spans"]                # SHP-1041 is not in this database
                 if s["attributes"].get("truemargin.exception_id", "x") not in remap
                 and "truemargin.exception_id" in s["attributes"]}
        self._spans = []
        for s in copy.deepcopy(u["spans"]):
            if s["traceId"] in other:
                continue
            a = s["attributes"]
            if a.get("truemargin.exception_id") in remap:
                a["truemargin.exception_id"] = remap[a["truemargin.exception_id"]]
            self._spans.append(s)
        kept = {s["attributes"].get("session.id") for s in self._spans}
        self._usage = [r for r in u["runtime_usage"] if r["session.id"] in kept]
        self.counts = [c for c in u["counts"] if c["shipment_ref"] == "SHP-1042"]

    def spans(self, start, end, log_group="aws/spans"):
        assert log_group == "aws/spans" and start < end
        return self._spans

    def runtime_usage(self, log_group, start, end):
        return self._usage


def test_the_daily_lambda_publishes_the_dashboard_metrics(lams, monkeypatch, capsys):
    import lambdas.ops_kpis.handler as h
    db = lams[0].__globals__["_db"]
    the_whole_month(lams)
    tracking_repo.record_bills(db, "SHP-1042", carrier_scac="ONEY", mbl=MBL, hbl=HBL, vessel="MERIDIAN HARMONY",
                               voyage="071E", isf_filed_at=None, eta=None)
    tracking_repo.add_container(db, "SHP-1042", BOX)
    sfn = FakeSfn()
    for name in load_json("terminal49/webhooks/sequence.json")["received_in_order"]:
        deliver(db, sfn, name)
    ids = raise_running_example(db)
    monkeypatch.setenv("USAGE_LOG_GROUP", "/aws/vendedlogs/bedrock-agentcore/usage")
    spans, cw = FakeSpans(ids), FakeCloudWatch()
    out = h.handler({}, db=db, cw=cw, spans_client=spans, counts=spans.counts, now=NOW)
    assert out["shipments"] == 1
    [call] = cw.calls
    assert call["Namespace"] == "TrueMargin/Ops"
    got = {(m["MetricName"], tuple((d["Name"], d["Value"]) for d in m.get("Dimensions", []))): m["Value"]
           for m in call["MetricData"]}
    assert {name for name, _ in got} <= set(report.METRICS)
    assert got[("LandedCostPct", ())] == 50.94 and got[("LandedCostJumpMax", ())] == 1.56
    assert got[("DaysOnWater", ())] == 31.4 and got[("DaysOverLaneMax", ())] == 0.0
    assert got[("MarginMovedPct", ())] == -0.93
    assert got[("CostPerShipmentMaxUsd", ())] == 0.885 and got[("AgentCostUnattributedUsd", ())] == 0.0044
    assert got[("ExceptionsPerShipment", (("Supplier", "FSLY"),))] == 2.0
    assert got[("OpenExceptionsOver7Days", ())] == 1.0
    assert all(m["Unit"] == report.METRICS[m["MetricName"]].unit for m in call["MetricData"])
    [line] = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    assert line["shipmentRef"] == "SHP-1042" and line["landedCostJumpPoints"] == "1.56"
    assert line["costliestException"] == str(ids["freight_vs_accrual"]) and line["runCostUsd"] == "0.8850"
    stored = ops_kpi_repo.latest_costs(db)
    assert stored["SHP-1042"]["totalMicroUsd"] == 885_011
    assert int(db.execute("SELECT micro_usd FROM ops.exception_cost WHERE exception_id = :e",
                          {"e": ids["freight_vs_accrual"]})[0]["micro_usd"]) == 199_849
