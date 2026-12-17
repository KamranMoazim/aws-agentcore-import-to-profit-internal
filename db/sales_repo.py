"""Shopify orders, their margins and the landed cost true-up, in the sales schema (day 19).

Every write takes the posting lock (db.posting_repo.LOCK) because each one reads the books and
posts to them: an order takes stock out of Inventory at the average cost of that moment, and a
true-up reads what a bill just posted to Inventory. One at a time keeps both right.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from db import ledger_repo
from db.executor import DatabaseError, Executor
from db.posting_repo import LOCK
from integrations.shopify_events import events as shopify
from truemargin import ledger, margin, posting
from truemargin.margin import Margin, usd
from truemargin.money import Money

TRUE_UP_TYPES = {"Freight Billed": ("volume", "bill_ref", "billed_on"),
                 "Entry Summary Filed": ("value", "entry_number", "filed_on")}
ACCRUALS = ("2100", "2110")         # what is still estimated for a shipment


@dataclass(frozen=True)
class Done:
    what: str                       # "recorded", "replayed", "skipped"
    ref: str
    entry_id: int | None = None


def _hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _lock(tx) -> None:
    tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": LOCK})


def _refused(fn):
    def wrap(*a, **kw):
        try:
            return fn(*a, **kw)
        except DatabaseError as e:
            raise ledger_repo.Refused(str(e)) from e
    wrap.__name__, wrap.__doc__ = fn.__name__, fn.__doc__
    return wrap


# ---------------------------------------------------------------- stock

def _layer(d: dict, ly: dict) -> margin.Layer:
    try:
        return margin.Layer(d["shipment_ref"], ly["sku"], date.fromisoformat(d["received_on"]), int(ly["units"]),
                            Money.of(ly["landed"], "USD"), Decimal(str(ly.get("volume", "0"))),
                            Money.of(ly.get("value", "0"), "USD"))
    except KeyError as e:
        raise ledger.Invalid(f"Goods Received layer: {e.args[0]} is required") from e


@_refused
def record_layers(db: Executor, event: posting.Event) -> Done:
    """The landed cost per SKU of a received shipment: each SKU's stock grows by its units and
    dollars. The layers must add up to what the receipt posted to Inventory."""
    d = event.detail
    layers = [_layer(d, ly) for ly in d.get("layers") or []]
    if not layers:
        return Done("skipped", d.get("shipment_ref", ""))
    with db.transaction() as tx:
        _lock(tx)
        if tx.execute("SELECT 1 AS x FROM sales.cost_layer WHERE event_id = :e LIMIT 1", {"e": event.id}):
            return Done("replayed", d["shipment_ref"])
        if not ledger_repo.find(tx, event.key):
            raise posting.NotReady(f"{d['shipment_ref']}: the receipt isn't on the books yet")
        entry = ledger_repo.get(tx, ledger_repo.find(tx, event.key))
        booked = sum(ln.usd.minor for ln in entry.lines if ln.account == "1310" and ln.side is ledger.Side.DEBIT)
        total = sum(ly.landed.minor for ly in layers)
        if total != booked:
            raise ledger.Invalid(f"{d['shipment_ref']}: layers add up to {usd(total)}, the receipt put {usd(booked)} "
                                 f"into Inventory")
        for ly in layers:
            tx.execute("""
                INSERT INTO sales.cost_layer (shipment_ref, sku, received_on, units, landed_minor, volume, value_minor,
                                              event_id)
                VALUES (:s, :sku, :d, :u, :l, :v, :val, :e)""",
                {"s": ly.shipment_ref, "sku": ly.sku, "d": ly.received_on, "u": ly.units, "l": ly.landed.minor,
                 "v": ly.volume, "val": ly.value.minor, "e": event.id})
            tx.execute("""
                INSERT INTO sales.stock_movement (sku, kind, ref, units, value_minor, shipment_ref, moved_on)
                VALUES (:sku, 'receipt', :ref, :u, :l, :s, :d)""",
                {"sku": ly.sku, "ref": event.id, "u": ly.units, "l": ly.landed.minor, "s": ly.shipment_ref,
                 "d": ly.received_on})
    return Done("recorded", d["shipment_ref"])


def pool(db: Executor, sku: str) -> margin.Pool:
    r = db.execute("""
        SELECT COALESCE(SUM(units), 0) AS units, COALESCE(SUM(value_minor), 0) AS value
        FROM sales.stock_movement WHERE sku = :s""", {"s": sku})[0]
    return margin.Pool(sku, int(r["units"]), usd(int(r["value"])))


def stock_value(db: Executor) -> Money:
    """All SKUs' pools together: ties to the Inventory account."""
    return usd(int(db.execute("SELECT COALESCE(SUM(value_minor), 0) AS v FROM sales.stock_movement")[0]["v"]))


def _costs_final(tx, skus: set[str]) -> bool:
    """True when every shipment that stocked these SKUs has no freight or duty still estimated."""
    if not skus:
        return True
    shipments = {r["shipment_ref"] for r in tx.execute(
        "SELECT DISTINCT shipment_ref FROM sales.cost_layer WHERE sku = ANY(CAST(:s AS text[]))",
        {"s": "{" + ",".join(sorted(skus)) + "}"})}
    return all(ledger_repo.balance(tx, acct, shipment_ref=s).minor == 0 for s in shipments for acct in ACCRUALS)


# ---------------------------------------------------------------- margins

def _insert_margin(tx, m: Margin, source_ref: str | None) -> None:
    tx.execute("""
        INSERT INTO sales.order_margin (order_id, version, kind, cause, product_sales_minor, discounts_minor,
            refunds_minor, shipping_charged_minor, cogs_minor, variance_minor, shipping_cost_minor, payment_fee_minor,
            contribution_minor, reason, source_ref)
        VALUES (:o, :v, :k, :c, :ps, :d, :r, :sc, :cogs, :var, :ship, :fee, :cm, :why, :ref)""",
        {"o": m.order_id, "v": m.version, "k": m.kind, "c": m.cause, "ps": m.product_sales.minor,
         "d": m.discounts.minor, "r": m.refunds.minor, "sc": m.shipping_charged.minor, "cogs": m.cogs.minor,
         "var": m.variance.minor, "ship": m.shipping_cost.minor, "fee": m.payment_fee.minor,
         "cm": m.contribution.minor, "why": m.reason, "ref": source_ref})


def _row_margin(r: dict) -> Margin:
    m = lambda k: usd(int(r[k]))  # noqa: E731
    return Margin(r["order_id"], int(r["version"]), r["kind"], r["cause"], m("product_sales_minor"),
                  m("discounts_minor"), m("refunds_minor"), m("shipping_charged_minor"), m("cogs_minor"),
                  m("variance_minor"), m("shipping_cost_minor"), m("payment_fee_minor"), r["reason"])


def margins(db: Executor, order_id: str) -> list[Margin]:
    return [_row_margin(r) for r in db.execute(
        "SELECT * FROM sales.order_margin WHERE order_id = :o ORDER BY version", {"o": order_id})]


def latest(db: Executor, order_id: str) -> Margin | None:
    ms = margins(db, order_id)
    return ms[-1] if ms else None


def compare(db: Executor) -> list[dict]:
    return db.execute("SELECT * FROM sales.order_margin_compare ORDER BY created_at, order_id")


# ---------------------------------------------------------------- orders and refunds

@_refused
def record_order(db: Executor, hook: shopify.Webhook, costs: margin.CostsToServe) -> Done:
    """An order: its lines, its COGS at the average cost right now, its estimated margin and
    the sale entry. The order id is the key: Shopify may deliver orders/create more than once."""
    order = shopify.order(hook.payload)
    with db.transaction() as tx:
        _lock(tx)
        if tx.execute("SELECT 1 AS x FROM sales.shop_order WHERE order_id = :o", {"o": order.order_id}):
            return Done("replayed", order.name)
        cogs_line: dict[str, Money] = {}
        cogs_sku: dict[str, Money] = {}
        pools: dict[str, margin.Pool] = {}
        for ln in order.lines:
            if not ln.sku:
                continue
            p = pools.get(ln.sku) or pool(tx, ln.sku)
            if p.units == 0 and not tx.execute("SELECT 1 AS x FROM sales.cost_layer WHERE sku = :s LIMIT 1",
                                               {"s": ln.sku}):
                raise posting.NotReady(f"{order.name}: no received stock of {ln.sku} on the books yet")
            cost, pools[ln.sku] = p.take(ln.quantity)
            cogs_line[ln.line_id] = cost
            cogs_sku[ln.sku] = cogs_sku.get(ln.sku, usd(0)) + cost
        sold_on = order.created_at.date()
        entry = margin.sale_entry(order, cogs_sku, sold_on)
        posted = ledger_repo.post(tx, entry)
        tx.execute("""
            INSERT INTO sales.shop_order (order_id, shop_domain, name, created_at, currency, test, event_id,
                                          payload_hash, entry_id)
            VALUES (:o, :shop, :n, :at, :cur, :t, :e, :h, :entry)""",
            {"o": order.order_id, "shop": hook.shop, "n": order.name, "at": order.created_at, "cur": order.currency,
             "t": order.test, "e": hook.event_id, "h": _hash(hook.payload), "entry": posted.entry_id})
        for ln in order.lines:
            tx.execute("""
                INSERT INTO sales.shop_order_line (order_id, line_id, sku, quantity, unit_price_minor, discount_minor,
                                                   cogs_minor)
                VALUES (:o, :l, :sku, :q, :p, :d, :c)""",
                {"o": order.order_id, "l": ln.line_id, "sku": ln.sku, "q": ln.quantity, "p": ln.price.minor,
                 "d": ln.discount.minor, "c": cogs_line.get(ln.line_id, usd(0)).minor})
        for sku, cost in cogs_sku.items():
            units = sum(ln.quantity for ln in order.lines if ln.sku == sku)
            tx.execute("""
                INSERT INTO sales.stock_movement (sku, kind, ref, units, value_minor, moved_on)
                VALUES (:sku, 'sale', :ref, :u, :v, :d)""",
                {"sku": sku, "ref": order.order_id, "u": -units, "v": -cost.minor, "d": sold_on})
        m = margin.estimate(order, cogs_line, costs, final=_costs_final(tx, set(cogs_sku)))
        _insert_margin(tx, m, hook.event_id)
    return Done("recorded", order.name, posted.entry_id)


def _order(tx, order_id: str) -> margin.Order | None:
    head = tx.execute("SELECT * FROM sales.shop_order WHERE order_id = :o", {"o": order_id})
    if not head:
        return None
    h = head[0]
    lines = tuple(margin.OrderLine(r["line_id"], r["sku"], int(r["quantity"]), usd(int(r["unit_price_minor"])),
                                   usd(int(r["discount_minor"])))
                  for r in tx.execute("SELECT * FROM sales.shop_order_line WHERE order_id = :o ORDER BY line_id",
                                      {"o": order_id}))
    return margin.Order(h["order_id"], h["name"], datetime.fromisoformat(h["created_at"]), lines,
                        currency=h["currency"].strip(), test=bool(h["test"]))


@_refused
def record_refund(db: Executor, hook: shopify.Webhook) -> Done:
    """Money back to the customer, before tax. Returned goods aren't put back in stock here:
    returns are light in this build (the warehouse decides what is resellable)."""
    with db.transaction() as tx:
        _lock(tx)
        order_id = str(hook.payload.get("order_id"))
        order = _order(tx, order_id)
        if order is None:
            raise posting.NotReady(f"refund for order {order_id}: the order hasn't been recorded yet")
        r = shopify.refund(hook.payload, order.currency)
        if tx.execute("SELECT 1 AS x FROM sales.refund WHERE refund_id = :r", {"r": r.refund_id}):
            return Done("replayed", r.refund_id)
        entry_id = None
        if r.amount.minor:
            entry_id = ledger_repo.post(tx, margin.refund_entry(r.refund_id, order, r.amount, r.on)).entry_id
        tx.execute("""
            INSERT INTO sales.refund (refund_id, order_id, created_at, amount_minor, event_id, entry_id)
            VALUES (:r, :o, :at, :a, :e, :entry)""",
            {"r": r.refund_id, "o": order_id, "at": r.created_at, "a": r.amount.minor, "e": hook.event_id,
             "entry": entry_id})
        last = latest(tx, order_id)
        _insert_margin(tx, margin.revise(last, cause=margin.REFUND, refunds=r.amount,
                                         reason=f"Refund of {r.amount.as_decimal()} to the customer"), r.refund_id)
    return Done("recorded", r.refund_id, entry_id)


# ---------------------------------------------------------------- the true-up

def _bill_variance(entry: ledger.Entry, shipment_ref: str) -> Money:
    """What the bill put on Inventory for this shipment: debit is more cost, credit is less."""
    return usd(sum(ln.signed_usd() for ln in entry.lines if ln.account == "1310" and ln.shipment_ref == shipment_ref))


@_refused
def true_up(db: Executor, event: posting.Event) -> Done:
    """After a bill for a received shipment posts, split what it added to (or took off)
    Inventory: the share of units already sold goes to 5010 and onto those orders' final
    margins; the rest stays in stock and moves the average for the next sale."""
    d = event.detail
    basis, ref_field, date_field = TRUE_UP_TYPES[event.type]
    shp = d.get("shipment_ref")
    if not shp:
        raise ledger.Invalid(f"{event.type}: shipment_ref is required")
    with db.transaction() as tx:
        _lock(tx)
        if tx.execute("SELECT 1 AS x FROM sales.true_up WHERE event_id = :e", {"e": event.id}):
            return Done("replayed", shp)
        bill_id = ledger_repo.find(tx, event.key)
        if bill_id is None:
            raise posting.NotReady(f"{shp}: {event.type} {event.id} isn't on the books yet")
        variance = _bill_variance(ledger_repo.get(tx, bill_id), shp)
        layer_rows = tx.execute("SELECT * FROM sales.cost_layer WHERE shipment_ref = :s ORDER BY sku", {"s": shp})
        if variance.minor and not layer_rows:
            raise posting.NotReady(f"{shp}: the bill hit Inventory but the shipment's cost layers aren't recorded")
        layers = [margin.Layer(r["shipment_ref"], r["sku"], date.fromisoformat(r["received_on"]), int(r["units"]),
                               usd(int(r["landed_minor"])), Decimal(str(r["volume"])), usd(int(r["value_minor"])))
                  for r in layer_rows]
        received = min((ly.received_on for ly in layers), default=date.min)
        sold = [margin.SoldLine(r["order_id"], r["line_id"], r["sku"], int(r["quantity"])) for r in tx.execute("""
            SELECT l.order_id, l.line_id, l.sku, l.quantity
            FROM sales.shop_order_line l JOIN sales.shop_order o ON o.order_id = l.order_id
            WHERE l.sku = ANY(CAST(:skus AS text[])) AND CAST(o.created_at AS date) >= :received
            ORDER BY o.created_at, l.order_id, l.line_id""",
            {"skus": "{" + ",".join(ly.sku for ly in layers) + "}", "received": received})] if layers else []
        on = date.fromisoformat(d[date_field])
        bill_ref = str(d.get(ref_field) or event.id)
        split = margin.true_up(variance, layers, sold, basis) if variance.minor else margin.TrueUp(variance, (), {})
        entry = margin.true_up_entry(f"trueup:{event.id}", on, shp, bill_ref, split) if variance.minor else None
        entry_id = ledger_repo.post(tx, entry).entry_id if entry else None
        final = all(ledger_repo.balance(tx, a, shipment_ref=shp).minor == 0 for a in ACCRUALS)
        tx.execute("""
            INSERT INTO sales.true_up (event_id, shipment_ref, bill_ref, basis, variance_minor, to_cogs_minor,
                                       to_inventory_minor, costs_final, entry_id, bill_entry_id, trued_up_on)
            VALUES (:e, :s, :b, :basis, :v, :c, :i, :f, :entry, :bill, :on)""",
            {"e": event.id, "s": shp, "b": bill_ref, "basis": basis, "v": variance.minor, "c": split.to_cogs.minor,
             "i": split.to_inventory.minor, "f": final, "entry": entry_id, "bill": bill_id, "on": on})
        for s in split.skus:
            tx.execute("""
                INSERT INTO sales.true_up_sku (event_id, sku, share_minor, sold_units, on_hand_units, to_cogs_minor,
                                               to_inventory_minor)
                VALUES (:e, :sku, :sh, :su, :oh, :c, :i)""",
                {"e": event.id, "sku": s.sku, "sh": s.share.minor, "su": s.sold_units, "oh": s.on_hand_units,
                 "c": s.to_cogs.minor, "i": s.to_inventory.minor})
            if s.to_inventory.minor:
                tx.execute("""
                    INSERT INTO sales.stock_movement (sku, kind, ref, units, value_minor, shipment_ref, moved_on)
                    VALUES (:sku, 'true_up', :ref, 0, :v, :s, :on)""",
                    {"sku": s.sku, "ref": event.id, "v": s.to_inventory.minor, "s": shp, "on": on})
        per_order: dict[str, Money] = {}
        for key, share in split.lines.items():
            order_id, line_id = key.split(":", 1)
            tx.execute("""
                INSERT INTO sales.true_up_line (event_id, order_id, line_id, share_minor) VALUES (:e, :o, :l, :s)""",
                {"e": event.id, "o": order_id, "l": line_id, "s": share.minor})
            per_order[order_id] = per_order.get(order_id, usd(0)) + share
        for s in sold:
            per_order.setdefault(s.order_id, usd(0))
        for order_id in sorted(per_order):
            last = latest(tx, order_id)
            share = per_order[order_id]
            _insert_margin(tx, margin.revise(
                last, cause=margin.TRUE_UP, kind=margin.FINAL if final else margin.ESTIMATED, variance=share,
                reason=f"{bill_ref} for {shp}: {share.as_decimal():+} landed cost on the units sold"), event.id)
    return Done("recorded", shp, entry_id)


def raise_exception(db: Executor, key: str, title: str, evidence: dict, shipment_ref: str | None = None) -> None:
    db.execute("""
        INSERT INTO ops.exception (exception_key, type, stage, status, owner_role, title, shipment_ref, evidence,
                                   raised_by)
        VALUES (:k, 'sales_refused', 'sales', 'open', 'controller', :title, :shp, CAST(:ev AS jsonb), 'sales')
        ON CONFLICT (exception_key) DO NOTHING""",
        {"k": key, "title": title[:300], "shp": shipment_ref, "ev": json.dumps(evidence, default=str)})
