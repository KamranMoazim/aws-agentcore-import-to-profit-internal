"""Day 28: the ops KPIs read from the tables earlier days fill, and the cost runs.

    landed cost %    ledger.journal_line by shipment_ref (days 16-17): FOB value is what
                     Loaded On Board put into Goods in transit; the estimate is what Costs
                     Accrued put into accrued freight and duty; bills are what Freight Billed
                     and Entry Summary Filed put into Accounts payable; what is still accrued
                     stands in for a bill not yet in
    days on water    logistics.milestone_event (day 6), through the same Track the workflow uses
    exceptions       ops.exception and ops.exception_event (day 21)
    margins          sales.order_margin (day 19), every version

Days 9 and 10 (freight bills as cost lines, landed cost runs) are being built in parallel. When
they land, shipment_costs() can read logistics.cost_line instead of the ledger; the KPI
function takes the same ShipmentCosts either way.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from db import fx_repo, tracking_repo
from db.executor import Executor
from truemargin.exceptions import aging
from truemargin.ops import cost, kpis

ACCRUAL_ACCOUNT = {"freight": "2100", "duty_and_fees": "2110"}
BILL_SOURCE = {"freight": "Freight Billed", "duty_and_fees": "Entry Summary Filed"}

# entries that stand: neither a reversal nor reversed
_STANDING = """e.reversal_of IS NULL
               AND NOT EXISTS (SELECT 1 FROM ledger.journal_entry r WHERE r.reversal_of = e.id)"""


def _sum(db: Executor, sql: str, params: dict) -> int:
    rows = db.execute(sql, params)
    v = rows[0]["s"] if rows else None
    return int(v) if v is not None else 0


def shipment_costs(db: Executor, shipment_ref: str) -> kpis.ShipmentCosts:
    p = {"s": shipment_ref}
    lines = f"""FROM ledger.journal_line l JOIN ledger.journal_entry e ON e.id = l.entry_id
                WHERE l.shipment_ref = :s AND {_STANDING}"""
    fob = _sum(db, f"""SELECT sum(l.functional_minor) AS s {lines}
                       AND e.source = 'Loaded On Board' AND l.account_code = '1300' AND l.side = 'debit'""", p)
    estimated, billed, open_ = {}, {}, {}
    for comp, acct in ACCRUAL_ACCOUNT.items():
        estimated[comp] = _sum(db, f"""SELECT sum(l.functional_minor) AS s {lines}
            AND e.source = 'Costs Accrued' AND l.account_code = :a AND l.side = 'credit'""", {**p, "a": acct})
        open_[comp] = _sum(db, f"""SELECT sum(CASE l.side WHEN 'credit' THEN l.functional_minor
                                                   ELSE -l.functional_minor END) AS s {lines}
            AND l.account_code = :a""", {**p, "a": acct})
        b = db.execute(f"""SELECT count(*) AS n, sum(l.functional_minor) AS s {lines}
            AND e.source = :src AND l.account_code = '2000' AND l.side = 'credit'""", {**p, "src": BILL_SOURCE[comp]})
        if b and int(b[0]["n"]):
            billed[comp] = int(b[0]["s"])
    final = set(billed) == set(ACCRUAL_ACCOUNT) and not any(open_.values())
    return kpis.ShipmentCosts(shipment_ref, fob, estimated, billed, open_, final)


def costing_runs(db: Executor, shipment_ref: str) -> kpis.ShipmentCosts | None:
    """Day 10's landed cost runs, when the shipment has any: version 1 is the estimate, the
    newest version is now, and it is final when its basis says so. None sends the caller back to
    the ledger (shipment_costs)."""
    rows = db.execute("""
        SELECT r.version, r.basis, r.goods_minor, r.freight_minor, r.duty_minor, r.fees_minor
        FROM costing.landed_cost_run r JOIN logistics.shipment s ON s.id = r.shipment_id
        WHERE s.shipment_ref = :s ORDER BY r.version""", {"s": shipment_ref})
    if not rows:
        return None
    first, last = rows[0], rows[-1]

    def parts(r):
        return {"freight": int(r["freight_minor"]), "duty_and_fees": int(r["duty_minor"]) + int(r["fees_minor"])}

    final = last["basis"] == "final"
    return kpis.ShipmentCosts(shipment_ref, int(first["goods_minor"]), parts(first),
                              parts(last) if final or len(rows) > 1 else {}, {"freight": 0, "duty_and_fees": 0}
                              if final else None, final)


def landed_costs(db: Executor, shipment_ref: str) -> kpis.ShipmentCosts:
    """Day 10's runs where they exist, the ledger otherwise."""
    return costing_runs(db, shipment_ref) or shipment_costs(db, shipment_ref)


def voyages(db: Executor, shipment_ref: str) -> list[kpis.Voyage]:
    return [kpis.voyage(c.number, tracking_repo.track(db, c.id)) for c in tracking_repo.containers(db, shipment_ref)]


def shipments_by_supplier(db: Executor) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in db.execute("""
            SELECT DISTINCT sup.code AS supplier_code, s.shipment_ref
            FROM logistics.shipment s
            JOIN logistics.shipment_po sp ON sp.shipment_id = s.id
            JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
            JOIN master.supplier sup ON sup.id = po.supplier_id"""):
        out.setdefault(r["supplier_code"], set()).add(r["shipment_ref"])
    return out


def _usd_minor(db: Executor, amount: int | None, currency: str | None, on: date) -> int | None:
    if amount is None or currency in (None, "USD"):
        return amount
    r = fx_repo.rate_on(db, currency, on)
    if r is None:
        return None                       # no rate: counted as zero against the cap, and said so
    return int((Decimal(amount) / r.rate).quantize(Decimal(1)))


def exception_rows(db: Executor) -> list[dict]:
    """Every exception with its reopen count, its shipment (through its PO when it has none of
    its own), and the money at risk in USD cents."""
    rows = db.execute("""
        SELECT x.id, x.exception_key, x.type, x.owner_role, x.status, x.supplier_code, x.po_number,
               COALESCE(x.shipment_ref, (SELECT s.shipment_ref FROM logistics.shipment s
                                         JOIN logistics.shipment_po sp ON sp.shipment_id = s.id
                                         JOIN purchasing.purchase_order po ON po.id = sp.purchase_order_id
                                         WHERE po.po_number = x.po_number ORDER BY s.id LIMIT 1)) AS shipment_ref,
               x.raised_at, x.resolved_at, x.resolved_by, x.resolution, x.amount_minor, x.currency,
               (SELECT count(*) FROM ops.exception_event ev
                WHERE ev.exception_id = x.id AND ev.action = 'reopen') AS reopened
        FROM ops.exception x ORDER BY x.id""")
    out = []
    for r in rows:
        r = dict(r)
        r["reopened"] = int(r["reopened"])
        on = aging.as_utc(r["resolved_at"] or r["raised_at"]).date()
        amt = int(r["amount_minor"]) if r["amount_minor"] is not None else None
        r["amount_usd_minor"] = _usd_minor(db, amt, r["currency"], on)
        out.append(r)
    return out


def exception_shipments(db: Executor) -> dict[str, str]:
    """exception id -> shipment, for placing agent spend."""
    return {str(r["id"]): r["shipment_ref"] for r in exception_rows(db) if r["shipment_ref"]}


def order_movements(db: Executor) -> tuple[list[kpis.OrderMovement], dict[str, str]]:
    rows = db.execute("""
        SELECT o.order_id, o.name, o.created_at, m.version, m.kind, m.cause, m.contribution_minor
        FROM sales.shop_order o JOIN sales.order_margin m ON m.order_id = o.order_id
        WHERE NOT o.test
        ORDER BY o.created_at, o.order_id, m.version""")
    by: dict[str, list[dict]] = {}
    head: dict[str, dict] = {}
    for r in rows:
        by.setdefault(r["order_id"], []).append(r)
        head[r["order_id"]] = r
    moves = [kpis.order_movement(oid, by[oid][0]["name"], by[oid][0]["created_at"], vs) for oid, vs in by.items()]
    latest = {oid: vs[-1]["kind"] for oid, vs in by.items()}
    return moves, latest


# ---------------------------------------------------------------- cost runs

def record_cost_run(db: Executor, costs: dict[str, cost.ShipmentCost], *, prices_version: str,
                    usage_records: int, computed_at: datetime, source: str = "recorded") -> int:
    with db.transaction() as tx:
        run_id = tx.execute("""INSERT INTO ops.cost_run (computed_at, prices_version, usage_records, source)
                               VALUES (:at, :v, :n, :src) RETURNING id""",
                            {"at": computed_at, "v": prices_version, "n": usage_records, "src": source})[0]["id"]
        for ship, c in costs.items():
            for comp, micro in c.micro.items():
                tx.execute("""INSERT INTO ops.shipment_cost (run_id, shipment_ref, component, quantity, micro_usd)
                              VALUES (:r, :s, :c, :q, :m)""",
                           {"r": run_id, "s": ship, "c": comp, "q": c.quantities[comp], "m": micro})
            for exc_id, micro in c.by_exception.items():
                tx.execute("""INSERT INTO ops.exception_cost (run_id, exception_id, shipment_ref, micro_usd)
                              VALUES (:r, :e, :s, :m)""", {"r": run_id, "e": int(exc_id), "s": ship, "m": micro})
        return int(run_id)


def latest_costs(db: Executor) -> dict[str, dict]:
    return {r["shipment_ref"]: {"totalMicroUsd": int(r["total_micro_usd"]),
                                "agentMicroUsd": int(r["agent_micro_usd"] or 0), "runId": int(r["run_id"]),
                                "pricesVersion": r["prices_version"]}
            for r in db.execute("SELECT * FROM ops.shipment_cost_latest ORDER BY shipment_ref")}
