"""Reorder points from measured lead times and real demand (day 15). Pure Python, Decimal only.

The reorder point is the stock at which an order has to go out so that it lands before the shelf
is empty, most of the time:

    reorder point = demand during the lead time + safety stock
    demand during the lead time = d x L
    safety stock = z x sqrt(L x sd_d^2 + d^2 x sd_L^2)

d and sd_d are the mean and standard deviation of daily demand, L and sd_L those of the lead time
in days, z the number of standard deviations for the service level (1.6449 for 95%: the order lands
before a stockout in 95 of 100 cycles). The first term under the root is demand moving while you
wait; the second is the wait itself moving. For goods that cross an ocean the second one is
usually the bigger, which is why the factory's quoted lead time (with no spread at all) understates
the reorder point twice: a shorter L and no sd_L.

Weekly sales are the input. A week the SKU was out of stock is left out: zero sales there measured
the shelf, not the customers. Daily figures come from weekly ones as mean / 7 and variance / 7.

What the formula assumes, and where it breaks:
  * demand is roughly normal and steady. Lumpy demand (a promotion, an influencer week, a hotel
    order) breaks that; spikes are flagged, and a known promotion is planned on its own.
  * lead times are independent of demand and of each other. Chinese New Year and peak season
    move every factory and every sailing at once.
  * the order can be any size. Factories have minimum order quantities and pack in cartons, and a
    container is cheapest full, so the suggestion is rounded up to the MOQ and the carton, and the
    buyer still fills the box across SKUs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal

from truemargin.inventory.lead_time import Stats

Z = {"0.90": Decimal("1.2816"), "0.95": Decimal("1.6449"), "0.975": Decimal("1.9600"),
     "0.98": Decimal("2.0537"), "0.99": Decimal("2.3263")}
SPIKE = 2                       # a week over twice the median is a spike
DAYS = Decimal(7)


def z_for(service_level: str | Decimal) -> Decimal:
    key = str(Decimal(str(service_level)).normalize())
    key = {"0.9": "0.90"}.get(key, key)
    if key not in Z:
        raise ValueError(f"service level {service_level} is not one of {', '.join(Z)}")
    return Z[key]


def ceil(x: Decimal) -> int:
    return int(x.to_integral_value(ROUND_CEILING))


def q(x: Decimal, places: str = "0.01") -> str:
    return str(x.quantize(Decimal(places), ROUND_HALF_EVEN))


@dataclass(frozen=True)
class Week:
    start: date
    units: int
    in_stock: bool = True


@dataclass(frozen=True)
class Demand:
    weeks_used: int
    weeks_left_out: tuple[str, ...]      # out of stock
    per_week: Decimal
    sd_week: Decimal
    spikes: tuple[str, ...]              # week starts over SPIKE x the median

    @property
    def per_day(self) -> Decimal:
        return self.per_week / DAYS

    @property
    def sd_day(self) -> Decimal:
        return (self.sd_week ** 2 / DAYS).sqrt()

    @property
    def lumpy(self) -> bool:
        return bool(self.spikes)

    def as_json(self) -> dict:
        return {"weeksUsed": self.weeks_used, "weeksLeftOut": list(self.weeks_left_out),
                "perWeek": q(self.per_week), "sdWeek": q(self.sd_week), "perDay": q(self.per_day, "0.0001"),
                "sdDay": q(self.sd_day, "0.0001"), "lumpy": self.lumpy, "spikes": list(self.spikes)}


def demand(weeks: list[Week]) -> Demand:
    used = [w for w in weeks if w.in_stock]
    if len(used) < 2:
        raise ValueError("need at least two in-stock weeks of sales")
    units = [Decimal(w.units) for w in used]
    n = len(units)
    mean = sum(units) / n
    sd = (sum((u - mean) ** 2 for u in units) / (n - 1)).sqrt()
    s = sorted(units)
    median = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2
    spikes = tuple(w.start.isoformat() for w in used if median > 0 and w.units > SPIKE * median)
    left_out = tuple(w.start.isoformat() for w in weeks if not w.in_stock)
    return Demand(n, left_out, mean, sd, spikes)


@dataclass(frozen=True)
class ReorderPoint:
    lead_days: Decimal
    lead_sd: Decimal
    z: Decimal
    during_lead: Decimal
    safety: Decimal

    @property
    def point(self) -> int:
        return ceil(self.during_lead + self.safety)

    def as_json(self) -> dict:
        return {"leadDays": q(self.lead_days, "0.1"), "leadSdDays": q(self.lead_sd, "0.1"), "z": str(self.z),
                "demandDuringLead": q(self.during_lead, "0.1"), "safetyStock": ceil(self.safety),
                "reorderPoint": self.point}


def reorder_point(d: Demand, lead_days: Decimal, lead_sd: Decimal, z: Decimal) -> ReorderPoint:
    if lead_days <= 0 or lead_sd < 0:
        raise ValueError("lead time must be positive")
    during = d.per_day * lead_days
    safety = z * (lead_days * d.sd_day ** 2 + d.per_day ** 2 * lead_sd ** 2).sqrt()
    return ReorderPoint(lead_days, lead_sd, z, during, safety)


def from_stats(d: Demand, lead: Stats, z: Decimal) -> ReorderPoint:
    return reorder_point(d, lead.mean, lead.sd, z)


def from_quote(d: Demand, quoted_days: int, z: Decimal) -> ReorderPoint:
    """What the planner gets from the quote: the quoted days, as if they never varied."""
    return reorder_point(d, Decimal(quoted_days), Decimal(0), z)


@dataclass(frozen=True)
class Suggestion:
    order_now: bool
    quantity: int
    order_up_to: int
    short_by: int
    rounded_for: str

    def as_json(self) -> dict:
        return {"orderNow": self.order_now, "quantity": self.quantity, "orderUpTo": self.order_up_to,
                "shortBy": self.short_by, "roundedFor": self.rounded_for}


def suggest(rp: ReorderPoint, position: int, d: Demand, review_days: int, moq: int, per_carton: int) -> Suggestion:
    """Order when the stock position (on hand + on order) is at or below the reorder point.

    Order up to the reorder point plus one review period's demand, then at least the MOQ, in
    whole cartons."""
    if moq < 0 or per_carton <= 0 or review_days < 0:
        raise ValueError("bad policy")
    up_to = rp.point + ceil(d.per_day * review_days)
    if position > rp.point:
        return Suggestion(False, 0, up_to, 0, "")
    need = up_to - position
    qty, why = need, "need"
    if qty < moq:
        qty, why = moq, "moq"
    if qty % per_carton:
        qty, why = qty + per_carton - qty % per_carton, why + "+carton"
    return Suggestion(True, qty, up_to, need, why)
