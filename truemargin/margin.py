"""Contribution margin per Shopify order, estimated at sale and final once the last bill lands
(day 19). Pure: no AWS, no database.

Contribution margin of an order:

    product sales - discounts - refunds + shipping charged          (net revenue)
    - cost of goods sold at the weighted average landed cost       (COGS)
    - landed cost variance for those units, once the bills land    (true-up)
    - outbound shipping label - payment processing fee              (costs to serve)

Sales tax is collected for the state and passed on: it is neither revenue nor cost here, and
TrueMargin does not compute it. Ad spend per order is out of scope.

At sale, COGS uses the SKU's weighted average landed cost, which includes freight and duty that
are only estimated. When a bill for the shipment posts after the goods are in the warehouse,
the difference (the variance, posted to Inventory by day 17) is split: the share for units
already sold moves to 5010 Landed cost variance and onto those orders' final margins; the share
for units still on hand stays in Inventory and raises the average for future sales.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Mapping

from truemargin import ledger
from truemargin.ledger import FUNCTIONAL, Entry, Line, Side
from truemargin.money import Money

ESTIMATED, FINAL = "estimated", "final"               # are the shipment's freight and duty final yet?
SALE, TRUE_UP, REFUND = "sale", "true_up", "refund"   # what made this version
SOURCE_SALE, SOURCE_REFUND, SOURCE_TRUE_UP = "Shopify Order", "Shopify Refund", "Landed Cost True-up"


def usd(minor: int) -> Money:
    return Money(minor, FUNCTIONAL)


def allocate(total: Money, weights: Mapping[str, int | Decimal]) -> dict[str, Money]:
    """Split total across keys in proportion to weights, to the cent, by largest remainder.

    The parts always add up to the total. Ties in the remainder go to the larger weight, then
    the key in sort order, so the same input always gives the same split. A negative total is
    split as its absolute value and given back negative.
    """
    keys = sorted(k for k, w in weights.items() if w > 0)
    if any(w < 0 for w in weights.values()):
        raise ledger.Invalid("weights must not be negative")
    if not keys:
        if total.minor:
            raise ledger.Invalid(f"nothing to allocate {total} to")
        return {}
    sign = -1 if total.minor < 0 else 1
    amount = abs(total.minor)
    w = {k: Decimal(weights[k]) for k in keys}
    whole = sum(w.values())
    exact = {k: Decimal(amount) * w[k] / whole for k in keys}
    floor = {k: int(exact[k]) for k in keys}
    left = amount - sum(floor.values())
    order = sorted(keys, key=lambda k: (-(exact[k] - floor[k]), -w[k], k))
    for k in order[:left]:
        floor[k] += 1
    return {k: Money(sign * floor[k], total.currency) for k in keys}


# ---------------------------------------------------------------- stock at weighted average cost

@dataclass(frozen=True)
class Layer:
    """One shipment's units of one SKU, received at a landed cost. Module 3's landed cost run
    produces these; until it does, the receipt event carries stand-in values."""
    shipment_ref: str
    sku: str
    received_on: date
    units: int
    landed: Money                   # all units, goods plus freight, duty and fees
    volume: Decimal = Decimal(0)    # cubic metres shipped: how freight was spread
    value: Money = usd(0)           # goods value: how duty was spread


@dataclass(frozen=True)
class Pool:
    """A SKU's stock: units on hand and what the books carry them at."""
    sku: str
    units: int
    value: Money

    def cost_of(self, quantity: int) -> Money:
        """COGS for `quantity` units at the weighted average, rounded half-even once.
        The last unit out takes whatever is left, so no cent stays behind."""
        if quantity <= 0:
            raise ledger.Invalid("quantity must be positive")
        if quantity > self.units:
            raise ledger.Invalid(f"{self.sku}: selling {quantity}, {self.units} on hand")
        if quantity == self.units:
            return self.value
        share = (Decimal(self.value.minor) * quantity / self.units).quantize(Decimal(1), "ROUND_HALF_EVEN")
        return usd(int(share))

    def take(self, quantity: int) -> tuple[Money, Pool]:
        cost = self.cost_of(quantity)
        return cost, Pool(self.sku, self.units - quantity, self.value - cost)

    @property
    def unit_cost(self) -> Decimal:
        return Decimal(self.value.minor) / 100 / self.units if self.units else Decimal(0)


# ---------------------------------------------------------------- orders

@dataclass(frozen=True)
class OrderLine:
    line_id: str
    sku: str | None
    quantity: int
    price: Money                    # per unit, before discounts
    discount: Money = usd(0)        # the whole line's share of discounts
    requires_shipping: bool = True

    @property
    def gross(self) -> Money:
        return Money(self.price.minor * self.quantity, self.price.currency)


@dataclass(frozen=True)
class Order:
    order_id: str
    name: str
    created_at: datetime
    lines: tuple[OrderLine, ...]
    shipping_charged: Money = usd(0)    # after shipping discounts
    currency: str = FUNCTIONAL
    test: bool = False

    @property
    def product_sales(self) -> Money:
        return usd(sum(ln.gross.minor for ln in self.lines))

    @property
    def discounts(self) -> Money:
        return usd(sum(ln.discount.minor for ln in self.lines))

    @property
    def charged(self) -> Money:
        """What the customer paid, before tax."""
        return self.product_sales - self.discounts + self.shipping_charged


@dataclass(frozen=True)
class CostsToServe:
    """Stand-in rates for what an order costs to ship and to collect, until the carrier's
    invoice and Shopify's payout report the real amounts. Shopify Payments' published US rate
    on the Basic plan is the default fee."""
    fee_bp: int = 290                               # 2.9%
    fee_fixed: Money = usd(30)                      # + 30 cents
    label_per_unit: Mapping[str, Money] = field(default_factory=dict)
    label_default: Money = usd(950)

    def payment_fee(self, charged: Money) -> Money:
        pct = (Decimal(charged.minor) * self.fee_bp / 10_000).quantize(Decimal(1), "ROUND_HALF_EVEN")
        return usd(int(pct) + self.fee_fixed.minor) if charged.minor > 0 else usd(0)

    def shipping_cost(self, order: Order) -> Money:
        return usd(sum(self.label_per_unit.get(ln.sku or "", self.label_default).minor * ln.quantity
                       for ln in order.lines if ln.requires_shipping))


@dataclass(frozen=True)
class Margin:
    order_id: str
    version: int
    kind: str
    cause: str
    product_sales: Money
    discounts: Money
    refunds: Money
    shipping_charged: Money
    cogs: Money
    variance: Money             # landed cost true-ups for the units sold (+ more cost, - less)
    shipping_cost: Money
    payment_fee: Money
    reason: str

    @property
    def net_revenue(self) -> Money:
        return self.product_sales - self.discounts - self.refunds + self.shipping_charged

    @property
    def contribution(self) -> Money:
        return self.net_revenue - self.cogs - self.variance - self.shipping_cost - self.payment_fee

    @property
    def percent(self) -> Decimal:
        if self.net_revenue.minor <= 0:
            return Decimal(0)
        return (Decimal(self.contribution.minor) * 100 / self.net_revenue.minor).quantize(Decimal("0.1"),
                                                                                           "ROUND_HALF_EVEN")

    def as_dict(self) -> dict:
        d = {k: getattr(self, k) for k in ("product_sales", "discounts", "refunds", "shipping_charged", "cogs",
                                           "variance", "shipping_cost", "payment_fee", "net_revenue",
                                           "contribution")}
        return {"order_id": self.order_id, "version": self.version, "kind": self.kind, "cause": self.cause,
                "reason": self.reason,
                **{k: str(v.as_decimal()) for k, v in d.items()}, "percent": str(self.percent)}


def estimate(order: Order, cogs: Mapping[str, Money], costs: CostsToServe, *, final: bool = False) -> Margin:
    """The margin at sale. cogs is per line_id, from the weighted average at that moment.
    final=True when every bill for the stock it sold had already landed."""
    if order.currency != FUNCTIONAL:
        raise ledger.Invalid(f"{order.name}: the store sells in {order.currency}; TrueMargin's books are in USD")
    missing = [ln.line_id for ln in order.lines if ln.sku and ln.line_id not in cogs]
    if missing:
        raise ledger.Invalid(f"{order.name}: no cost for lines {missing}")
    return Margin(order.order_id, 1, FINAL if final else ESTIMATED, SALE, order.product_sales, order.discounts, usd(0),
                  order.shipping_charged, usd(sum(m.minor for m in cogs.values())), usd(0),
                  costs.shipping_cost(order), costs.payment_fee(order.charged),
                  "At sale: all bills for this stock had landed" if final
                  else "At sale: freight and duty partly estimated")


def revise(m: Margin, *, cause: str, reason: str, kind: str | None = None, variance: Money | None = None,
           refunds: Money | None = None) -> Margin:
    """The next version of a margin. Earlier versions are kept as they were.

    A true-up adds the order's share of a variance; a refund adds to refunds. The payment fee
    stays as charged at sale: Shopify keeps it on a refund."""
    if cause not in (TRUE_UP, REFUND):
        raise ledger.Invalid(f"a margin is revised by a true-up or a refund, not {cause!r}")
    return replace(m, version=m.version + 1, kind=kind or m.kind, cause=cause, reason=reason,
                   variance=m.variance + (variance or usd(0)), refunds=m.refunds + (refunds or usd(0)))


# ---------------------------------------------------------------- the true-up

@dataclass(frozen=True)
class SoldLine:
    order_id: str
    line_id: str
    sku: str
    units: int


@dataclass(frozen=True)
class SkuSplit:
    sku: str
    share: Money                # this SKU's part of the variance
    sold_units: int
    on_hand_units: int
    to_cogs: Money
    to_inventory: Money


@dataclass(frozen=True)
class TrueUp:
    variance: Money
    skus: tuple[SkuSplit, ...]
    lines: Mapping[str, Money]          # (order_id, line_id) joined as "order:line" -> its share

    @property
    def to_cogs(self) -> Money:
        return usd(sum(s.to_cogs.minor for s in self.skus))

    @property
    def to_inventory(self) -> Money:
        return usd(sum(s.to_inventory.minor for s in self.skus))


BASIS = {"freight": "volume", "duty": "value"}


def line_key(order_id: str, line_id: str) -> str:
    return f"{order_id}:{line_id}"


def true_up(variance: Money, layers: Iterable[Layer], sold: Iterable[SoldLine], basis: str = "volume") -> TrueUp:
    """Split a variance posted to Inventory between the units of the shipment already sold and
    those still on hand.

    1. Spread it over the shipment's SKUs the way the cost was spread: freight by volume,
       duty by value.
    2. For each SKU, split its share between units sold since the receipt and units still on
       hand, by units.
    3. Give the sold share to the order lines that sold them, by units.

    Every step is a largest-remainder split, so each level adds up to the cent.
    """
    layers = list(layers)
    if not layers:
        raise ledger.Invalid("no received stock to true up")
    weight = {ly.sku: (ly.volume if basis == "volume" else Decimal(ly.value.minor)) for ly in layers}
    if not any(weight.values()):
        weight = {ly.sku: Decimal(ly.units) for ly in layers}
    shares = allocate(variance, weight)
    sold_by_sku: dict[str, list[SoldLine]] = {}
    for s in sold:
        sold_by_sku.setdefault(s.sku, []).append(s)
    splits, per_line = [], {}
    for ly in sorted(layers, key=lambda x: x.sku):
        share = shares.get(ly.sku, Money(0, variance.currency))
        lines = sold_by_sku.get(ly.sku, [])
        sold_units = min(ly.units, sum(s.units for s in lines))
        on_hand = ly.units - sold_units
        parts = allocate(share, {"sold": sold_units, "on_hand": on_hand}) if share.minor else {}
        to_cogs = parts.get("sold", Money(0, variance.currency))
        to_inv = parts.get("on_hand", Money(0, variance.currency))
        if to_cogs.minor:
            per_line.update(allocate(to_cogs, {line_key(s.order_id, s.line_id): s.units for s in lines}))
        splits.append(SkuSplit(ly.sku, share, sold_units, on_hand, to_cogs, to_inv))
    return TrueUp(variance, tuple(splits), per_line)


# ---------------------------------------------------------------- journal entries

def sale_entry(order: Order, cogs_by_sku: Mapping[str, Money], on: date) -> Entry:
    """At sale: revenue into the Shopify payout receivable, and the goods out of Inventory at
    the weighted average. Fees and labels post when the payout and the carrier bill arrive."""
    lines = []
    if order.charged.minor:
        lines.append(Line("1100", Side.DEBIT, order.charged, None, f"{order.name}: owed by Shopify until the payout"))
    if order.discounts.minor:
        lines.append(Line("4010", Side.DEBIT, order.discounts, None, f"{order.name}: discounts"))
    if order.product_sales.minor:
        lines.append(Line("4000", Side.CREDIT, order.product_sales, None, f"{order.name}: product sales"))
    if order.shipping_charged.minor:
        lines.append(Line("4100", Side.CREDIT, order.shipping_charged, None, f"{order.name}: shipping charged"))
    for sku, cost in sorted(cogs_by_sku.items()):
        if cost.minor:
            lines += [Line("5000", Side.DEBIT, cost, None, f"{order.name}: {sku} at average cost", sku=sku),
                      Line("1310", Side.CREDIT, cost, None, f"{order.name}: {sku} out of stock", sku=sku)]
    e = Entry(f"shopify:order:{order.order_id}", on, f"Shopify order {order.name}", tuple(lines),
              source=SOURCE_SALE, source_ref=order.order_id)
    ledger.validate(e)
    return e


def refund_entry(refund_id: str, order: Order, amount: Money, on: date) -> Entry:
    e = Entry(f"shopify:refund:{refund_id}", on, f"Refund on Shopify order {order.name}", (
        Line("4020", Side.DEBIT, amount, None, f"{order.name}: refunded to the customer"),
        Line("1100", Side.CREDIT, amount, None, f"{order.name}: comes off the next payout")),
        source=SOURCE_REFUND, source_ref=order.order_id)
    ledger.validate(e)
    return e


def true_up_entry(key: str, on: date, shipment_ref: str, bill_ref: str, t: TrueUp) -> Entry | None:
    """Move the sold units' share of a variance from Inventory to 5010. None if nothing was sold."""
    lines = []
    for s in t.skus:
        if not s.to_cogs.minor:
            continue
        amt = Money(abs(s.to_cogs.minor), FUNCTIONAL)
        more = s.to_cogs.minor > 0
        dims = {"shipment_ref": shipment_ref, "sku": s.sku}
        lines += [Line("5010", Side.DEBIT if more else Side.CREDIT, amt, None,
                       f"Share of {s.sold_units} {s.sku} already sold", **dims),
                  Line("1310", Side.CREDIT if more else Side.DEBIT, amt, None,
                       f"Out of stock: {s.on_hand_units} still on hand keep the rest", **dims)]
    if not lines:
        return None
    e = Entry(key, on, f"True-up {bill_ref} for {shipment_ref}: the share of units already sold", tuple(lines),
              source=SOURCE_TRUE_UP, source_ref=bill_ref)
    ledger.validate(e)
    return e
