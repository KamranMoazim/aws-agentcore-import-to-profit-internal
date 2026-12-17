"""Which customer orders does a late container break?

An open order line for a SKU on the container waits for it only if the stock on hand doesn't
cover it. Stock goes to the oldest orders first (that is how the warehouse picks), so the
newest orders are the ones that wait. A waiting line is late when the day it can now ship is
after the day the customer was promised.

All of this is arithmetic on dates and counts. No model is involved.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

# Discharge to "can ship to a customer": customs release, pickup, drayage, receiving, putaway.
DEFAULT_LEAD_DAYS = 6


@dataclass(frozen=True)
class OrderLine:
    order_id: str
    order_name: str            # "#1042": what the customer sees
    created_at: datetime
    sku: str
    quantity: int              # still to ship
    promised_on: date


@dataclass(frozen=True)
class LateOrder:
    order_id: str
    order_name: str
    promised_on: date
    ships_on: date | None      # None: this container doesn't cover it either
    days_late: int | None
    newly_late: bool           # on time with the first ETA, late with the current one
    lines: tuple[tuple[str, int], ...]   # (sku, units waiting)

    def as_dict(self) -> dict:
        return {"order": self.order_name, "orderId": self.order_id, "promisedOn": self.promised_on.isoformat(),
                "shipsOn": self.ships_on.isoformat() if self.ships_on else None, "daysLate": self.days_late,
                "newlyLate": self.newly_late, "lines": [{"sku": s, "units": q} for s, q in self.lines]}


@dataclass(frozen=True)
class SkuPosition:
    sku: str
    on_hand: int
    open_units: int            # ordered, not shipped
    waiting_units: int         # not covered by stock: they wait for the container
    inbound: int               # on this container
    short_after_arrival: int   # still not covered once it lands

    def as_dict(self) -> dict:
        return {"sku": self.sku, "onHand": self.on_hand, "openUnits": self.open_units,
                "waitingUnits": self.waiting_units, "inbound": self.inbound,
                "shortAfterArrival": self.short_after_arrival}


@dataclass(frozen=True)
class Impact:
    ships_on_before: date | None
    ships_on_now: date | None
    skus: tuple[SkuPosition, ...]
    late_orders: tuple[LateOrder, ...]
    waiting_orders: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def newly_late(self) -> tuple[LateOrder, ...]:
        return tuple(o for o in self.late_orders if o.newly_late)

    def as_dict(self) -> dict:
        return {"shipsOnBefore": self.ships_on_before.isoformat() if self.ships_on_before else None,
                "shipsOnNow": self.ships_on_now.isoformat() if self.ships_on_now else None,
                "waitingOrders": self.waiting_orders, "lateOrders": [o.as_dict() for o in self.late_orders],
                "newlyLate": len(self.newly_late), "skus": [s.as_dict() for s in self.skus],
                "notes": list(self.notes)}


def ships_on(eta: date | None, lead_days: int = DEFAULT_LEAD_DAYS) -> date | None:
    return eta + timedelta(days=lead_days) if eta else None


def impact(*, lines: list[OrderLine], on_hand: dict[str, int], inbound: dict[str, int],
           original_eta: date | None, current_eta: date | None,
           lead_days: int = DEFAULT_LEAD_DAYS) -> Impact:
    before, now = ships_on(original_eta, lead_days), ships_on(current_eta, lead_days)
    by_sku: dict[str, list[OrderLine]] = defaultdict(list)
    for ln in lines:
        if ln.sku in inbound and ln.quantity > 0:
            by_sku[ln.sku].append(ln)
    waiting: dict[str, dict[str, int]] = defaultdict(dict)      # order_id -> sku -> units
    uncovered: dict[str, dict[str, int]] = defaultdict(dict)    # beyond this container too
    positions = []
    for sku in sorted(inbound):
        stock, arriving = max(on_hand.get(sku, 0), 0), inbound[sku]
        open_units = waiting_units = 0
        for ln in sorted(by_sku[sku], key=lambda x: (x.created_at, x.order_name)):
            open_units += ln.quantity
            from_stock = min(stock, ln.quantity)
            stock -= from_stock
            rest = ln.quantity - from_stock
            if rest:
                waiting_units += rest
                from_box = min(arriving, rest)
                arriving -= from_box
                if from_box:
                    waiting[ln.order_id][sku] = waiting[ln.order_id].get(sku, 0) + from_box
                if rest - from_box:
                    uncovered[ln.order_id][sku] = uncovered[ln.order_id].get(sku, 0) + rest - from_box
        positions.append(SkuPosition(sku, max(on_hand.get(sku, 0), 0), open_units, waiting_units, inbound[sku],
                                     max(waiting_units - inbound[sku], 0)))
    first = {ln.order_id: ln for ln in sorted(lines, key=lambda x: x.created_at)}
    late = []
    for order_id in sorted(set(waiting) | set(uncovered), key=lambda o: (first[o].created_at, first[o].order_name)):
        o = first[order_id]
        promised = min(ln.promised_on for ln in lines if ln.order_id == order_id)
        parts = {**waiting.get(order_id, {})}
        for s, q in uncovered.get(order_id, {}).items():
            parts[s] = parts.get(s, 0) + q
        if uncovered.get(order_id):
            late.append(LateOrder(order_id, o.order_name, promised, None, None, False, tuple(sorted(parts.items()))))
            continue
        if now is None or now <= promised:
            continue
        was_late = before is not None and before > promised
        late.append(LateOrder(order_id, o.order_name, promised, now, (now - promised).days, not was_late,
                              tuple(sorted(parts.items()))))
    notes = []
    if any(p.short_after_arrival for p in positions):
        notes.append("Some open orders are not covered even after this container lands; they need the next PO.")
    return Impact(before, now, tuple(positions), tuple(late), len(set(waiting) | set(uncovered)), tuple(notes))
