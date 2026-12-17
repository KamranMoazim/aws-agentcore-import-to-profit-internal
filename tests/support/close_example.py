"""The running example at a month end (day 30): day 17's ledger events, day 18's revaluations,
day 19's December sales and freight true-up, replayed in date order through the real posting rules,
beside what logistics, the warehouse, AP and the bank say (tests/fixtures/close/running_example.json)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from integrations.shopify_events import events as shopify
from lambdas.sales.handler import COSTS
from tests.conftest import load_json
from tests.support.fx import rates_by_currency
from tests.support.sales import FREIGHT_VARIANCE, december, layers
from truemargin import fx, margin
from truemargin.evidence import close
from truemargin.freight.bill import FreeTimeRecord
from truemargin.inventory import reconcile
from truemargin.inventory.stock import StockLevel
from truemargin.money import Money
from truemargin.payments import runs
from truemargin.posting import Event, Journal

NOV, DEC = date(2026, 11, 30), date(2026, 12, 31)
OCT = date(2026, 10, 31)
BILL = "BWF-INV-26-4471"
RATES = rates_by_currency()
X = load_json("close/running_example.json")


def usd(s: str) -> Money:
    return Money.of(s, "USD")


def rate_on(on: date) -> tuple[Decimal, date]:
    d = max(k for k in RATES["CNY"] if k <= on)
    return RATES["CNY"][d], d


def orders():
    return [shopify.order(shopify.from_eventbridge(e).payload) for e in december()
            if e["detail"]["metadata"]["X-Shopify-Topic"] == "orders/create"]


class Example:
    """The books and the sub-ledgers as they stand on `until`."""

    def __init__(self, until: date, revalue: tuple[date, ...] = (OCT, NOV)):
        self.until = until
        self.journal = Journal(rates=RATES)
        self.pools = {ly.sku: margin.Pool(ly.sku, ly.units, ly.landed) for ly in layers()}
        self.received = False
        self.margins: list[close.MarginRow] = []
        self.names: dict[str, str] = {}
        self.true_up: margin.TrueUp | None = None
        raw = load_json("ledger/shp_1042_events.json")["events"]
        ev = [Event.from_eventbridge(e) for e in raw]
        pay = Event.from_eventbridge(load_json("ledger/brightway_payment.json")["events"][0])
        os_ = orders()
        steps = [(date(2026, 9, 5), lambda: self._post(ev[0])), (date(2026, 9, 8), lambda: self._post(ev[1])),
                 (date(2026, 10, 28), lambda: self._post(ev[2])), (date(2026, 10, 28), lambda: self._post(ev[3])),
                 (date(2026, 10, 30), lambda: self._post(ev[4]))]
        steps += [(d, (lambda d=d: self._revalue(d))) for d in revalue]
        steps += [(date(2026, 11, 27), lambda: self._post(ev[5])), (date(2026, 12, 2), lambda: self._receive(ev[6])),
                  (date(2026, 12, 8), lambda: self._post(pay)), (date(2026, 12, 28), lambda: self._bill(ev[7], os_[:4]))]
        steps += [(o.created_at.date(), (lambda o=o: self._sell(o))) for o in os_]
        order = {id(s): n for n, s in enumerate(steps)}
        for d, step in sorted(steps, key=lambda s: (s[0], order[id(s)])):
            if d <= until:
                step()

    @property
    def entries(self):
        return self.journal.entries

    def _post(self, e: Event):
        self.journal.post(e)

    def _revalue(self, on: date):
        items = [i for i in close.open_cny_items(self.entries, on) if i.foreign.minor > 0]
        rate, rate_date = rate_on(on)
        e = fx.revaluation(on, items, rate, rate_date) if items else None
        if e is not None:
            self.journal.entries.append(e)

    def _receive(self, e: Event):
        self._post(e)
        self.received = True

    def _sell(self, o):
        cogs_line, cogs_sku = {}, {}
        for ln in o.lines:
            cost, self.pools[ln.sku] = self.pools[ln.sku].take(ln.quantity)
            cogs_line[ln.line_id] = cost
            cogs_sku[ln.sku] = cogs_sku.get(ln.sku, Money(0, "USD")) + cost
        self.journal.entries.append(margin.sale_entry(o, cogs_sku, o.created_at.date()))
        m = margin.estimate(o, cogs_line, COSTS, final=self.true_up is not None)
        self.names[o.name] = o.order_id
        self.margins.append(close.MarginRow(o.name, "SHP-1042", m.kind, m.contribution))

    def _bill(self, e: Event, sold_orders):
        self._post(e)
        sold = [margin.SoldLine(o.order_id, ln.line_id, ln.sku, ln.quantity) for o in sold_orders for ln in o.lines]
        self.true_up = t = margin.true_up(FREIGHT_VARIANCE, layers(), sold, "volume")
        entry = margin.true_up_entry(f"trueup:{e.id}", date(2026, 12, 28), "SHP-1042", BILL, t)
        self.journal.entries.append(entry)
        for s in t.skus:                                  # the unsold share stays on the shelf's cost
            p = self.pools[s.sku]
            self.pools[s.sku] = margin.Pool(p.sku, p.units, p.value + s.to_inventory)
        # Day 19 revises the margins of the orders sold before the final bill, and calls them final.
        for k, m in enumerate(self.margins):
            share = sum((v.minor for key, v in t.lines.items() if key.startswith(self.names[m.order_id] + ":")), 0)
            self.margins[k] = close.MarginRow(m.order_id, m.shipment_ref, "final", m.contribution - Money(share, "USD"))


def shipments() -> list[close.ShipmentStatus]:
    def d(v):
        return date.fromisoformat(v) if v else None
    return [close.ShipmentStatus(s["ref"], s["incoterm"], d(s["cargo_ready"]), d(s["on_board"]), d(s["arrived"]),
                                 d(s["received"])) for s in X["shipments"]]


def free_time() -> list[close.FreeTime]:
    out = []
    for f in X["free_time"]:
        r = FreeTimeRecord(f["container"], f["demurrage_days"], usd(f["demurrage"]), f["detention_days"],
                           usd(f["detention"]), date.fromisoformat(f["full_out"]), date.fromisoformat(f["empty_in"]))
        out.append(close.FreeTime(f["shipment_ref"], r, date.fromisoformat(f["bill"]["billed_on"])))
    return out


def payments(until: date) -> list[close.Payment]:
    out = []
    for p in X["payments"]:
        approved = date.fromisoformat(p["approved_on"])
        if approved > until:
            continue
        src = p.get("source_ref") or runs.bill_ref(*p["bill"])
        out.append(close.Payment(p["run_ref"], src, p["payee"], Money.of(p["amount"], p["currency"]), p["status"],
                                 approved, date.fromisoformat(p["released_on"]) if p["released_on"] else None,
                                 p["ledger_key"]))
    return out


def known_skus() -> set[str]:
    return {s["sku"] for s in load_json("example/master.json")["skus"]}


def stock(ex: Example) -> tuple[list[StockLevel], dict[str, reconcile.Book]]:
    if not ex.received:
        return [], {}
    books = {sku: reconcile.Book(sku, p.units, p.value.minor) for sku, p in sorted(ex.pools.items())}
    levels = [StockLevel(sku, X["warehouse"], "A-01", b.on_hand, 0, b.on_hand, 0, 0) for sku, b in books.items()]
    levels += [StockLevel(d["sku"], X["warehouse"], d["bin"], d["units"], 0, 0, 0, 0) for d in X["damaged"]]
    return levels, books


def inputs(until: date, chain: dict | None = None, revalue: tuple[date, ...] = (OCT, NOV)) -> close.CloseInputs:
    ex = Example(until, revalue)
    levels, books = stock(ex)
    rate, rate_date = rate_on(until)
    variances = []
    if ex.true_up is not None:
        sold = tuple(margin.SoldLine(o.order_id, ln.line_id, ln.sku, ln.quantity) for o in orders()[:4] for ln in o.lines)
        variances.append(close.Variance(BILL, "SHP-1042", date(2026, 12, 28), FREIGHT_VARIANCE, "volume",
                                        tuple(layers()), sold))
    notes = [close.DebitNote(d["number"], d["supplier_code"], d["shipment_ref"], d["status"], usd(d["amount"]))
             for d in X["debit_notes"]] if ex.received else []
    return close.CloseInputs(until, list(ex.entries), shipments(), free_time(), rate, rate_date, levels, books,
                             known_skus(), variances, list(ex.margins), notes, payments(until), chain)
