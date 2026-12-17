"""Inventory at weighted average cost (day 14). Pure: no AWS, no database.

This is the rule book. The same rules run in Postgres (`inventory.apply_movement` and
`inventory.apply_true_up` in db/migrations/V022__wac.sql) under a row lock per SKU; the tests
feed both the same movements and compare them cent for cent, and compare both with day 19's
`margin.Pool`.

A SKU's stock is two numbers: units on hand and what the books carry them at (integer cents).
The weighted average cost is their ratio, never stored as the truth.

- **Receipt**: units and their landed cost are added. The average moves towards the new cost
  in proportion to the units.
- **Issue** (a sale): units leave at the average, rounded half-even to the cent once. The last
  unit takes whatever value is left, so no cent stays behind on an empty shelf.
- **True-up**: a bill lands after the goods did, and changes what one receipt (a layer) cost.
  The part for the layer's units still on the shelf stays in stock and moves the average; the
  part for its units already sold is reported for 5010 Landed cost variance. Under WAC every sale
  takes a slice of every layer in the pool, so a layer's units still on hand are its original
  units times, for each issue since, on hand after over on hand before. Nothing on hand means
  everything goes to the sold side.
- **Adjustment**: units found or lost in a count (day 15), out at the average, in at a value given.

Also here, for the article's comparison: what the same lamps cost under FIFO and under a
standard cost.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from typing import Iterable, Sequence

RECEIPT, ISSUE, TRUE_UP, ADJUSTMENT = "receipt", "issue", "true_up", "adjustment"
KINDS = (RECEIPT, ISSUE, TRUE_UP, ADJUSTMENT)


class Refused(ValueError):
    """A movement the stock cannot take: selling more than is on hand, negative value."""


@dataclass(frozen=True)
class Position:
    sku: str
    on_hand: int = 0
    value_minor: int = 0

    @property
    def unit_cost(self) -> Decimal:
        """Dollars per unit, to 4 places, for people. The truth is value / on hand."""
        if not self.on_hand:
            return Decimal("0.0000")
        return (Decimal(self.value_minor) / self.on_hand / 100).quantize(Decimal("0.0001"), ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Movement:
    sku: str
    kind: str
    ref: str
    units: int              # + in, - out, 0 for a true-up
    value_minor: int        # what entered (+) or left (-) the stock
    before: Position
    after: Position
    sold_minor: int = 0     # true-up only: the share of units already sold, for 5010


def share_half_even(value_minor: int, units: int, on_hand: int) -> int:
    """value * units / on_hand, rounded half-even to a whole cent, in integers only."""
    if on_hand <= 0 or value_minor < 0 or units < 0:
        raise Refused("nothing to take a share of")
    q, r = divmod(value_minor * units, on_hand)
    if 2 * r > on_hand or (2 * r == on_hand and q % 2 == 1):
        q += 1
    return q


def issue_cost(pos: Position, units: int) -> int:
    """What `units` cost at the average now. Same rule as day 19's margin.Pool.cost_of."""
    if units <= 0:
        raise Refused(f"{pos.sku}: issue a positive number of units, not {units}")
    if units > pos.on_hand:
        raise Refused(f"{pos.sku}: issuing {units}, {pos.on_hand} on hand")
    if units == pos.on_hand:
        return pos.value_minor
    return share_half_even(pos.value_minor, units, pos.on_hand)


def receive(pos: Position, ref: str, units: int, value_minor: int) -> Movement:
    if units <= 0:
        raise Refused(f"{pos.sku}: a receipt adds units, not {units}")
    if value_minor < 0:
        raise Refused(f"{pos.sku}: a receipt cannot carry a negative cost")
    after = Position(pos.sku, pos.on_hand + units, pos.value_minor + value_minor)
    return Movement(pos.sku, RECEIPT, ref, units, value_minor, pos, after)


def issue(pos: Position, ref: str, units: int) -> Movement:
    cost = issue_cost(pos, units)
    after = Position(pos.sku, pos.on_hand - units, pos.value_minor - cost)
    return Movement(pos.sku, ISSUE, ref, -units, -cost, pos, after)


def adjust(pos: Position, ref: str, units: int, value_minor: int = 0) -> Movement:
    """Count differences: out at the average, in at a value given, or units 0 to revalue."""
    if units < 0:
        cost = issue_cost(pos, -units)
        after = Position(pos.sku, pos.on_hand + units, pos.value_minor - cost)
        return Movement(pos.sku, ADJUSTMENT, ref, units, -cost, pos, after)
    if units > 0 and value_minor < 0:
        raise Refused(f"{pos.sku}: units found cannot carry a negative cost")
    after = Position(pos.sku, pos.on_hand + units, pos.value_minor + value_minor)
    if after.value_minor < 0 or (after.on_hand == 0 and after.value_minor != 0):
        raise Refused(f"{pos.sku}: stock would be carried at {after.value_minor} cents for {after.on_hand} units")
    return Movement(pos.sku, ADJUSTMENT, ref, units, value_minor, pos, after)


# ---------------------------------------------------------------- the true-up

def remaining(layer_units: int, outflows: Iterable[tuple[int, int]]) -> Fraction:
    """A layer's units still on hand under WAC. `outflows` are (on hand before, on hand after)
    of every issue or adjustment out since the layer's receipt, in order. Exact: a fraction."""
    left = Fraction(layer_units)
    for before, after in outflows:
        if before <= 0 or after < 0 or after > before:
            raise Refused(f"not an outflow: {before} -> {after}")
        left *= Fraction(after, before)
    return left


def split(share_minor: int, layer_units: int, still_on_hand: Fraction) -> tuple[int, int]:
    """(to inventory, to sold) for a layer's share of a variance, to the cent.

    Largest remainder between the two parts, by units: the same rule and tie-breaks as
    margin.allocate (bigger remainder, then bigger weight, then "on_hand" before "sold"),
    so with one layer and nothing else received this is exactly day 19's split."""
    if layer_units <= 0 or still_on_hand < 0 or still_on_hand > layer_units:
        raise Refused(f"cannot split over {still_on_hand} of {layer_units} units")
    if share_minor == 0:
        return 0, 0
    sign = -1 if share_minor < 0 else 1
    amount = abs(share_minor)
    weights = {"on_hand": still_on_hand, "sold": Fraction(layer_units) - still_on_hand}
    keys = sorted(k for k, w in weights.items() if w > 0)
    exact = {k: amount * weights[k] / layer_units for k in keys}
    floor = {k: int(exact[k]) for k in keys}
    left = amount - sum(floor.values())
    for k in sorted(keys, key=lambda k: (-(exact[k] - floor[k]), -weights[k], k))[:left]:
        floor[k] += 1
    return sign * floor.get("on_hand", 0), sign * floor.get("sold", 0)


def true_up(pos: Position, ref: str, share_minor: int, layer_units: int, still_on_hand: Fraction) -> Movement:
    to_stock, to_sold = split(share_minor, layer_units, still_on_hand)
    if pos.on_hand == 0:                       # an empty shelf keeps nothing: all of it was sold
        to_stock, to_sold = 0, share_minor
    if pos.value_minor + to_stock < 0:
        raise Refused(f"{pos.sku}: a credit of {-to_stock} cents is more than the stock's {pos.value_minor}")
    after = Position(pos.sku, pos.on_hand, pos.value_minor + to_stock)
    return Movement(pos.sku, TRUE_UP, ref, 0, to_stock, pos, after, to_sold)


# ---------------------------------------------------------------- a book of SKUs, in memory

@dataclass
class Book:
    """The SQL functions, in Python: a position per SKU and the movements in order."""
    positions: dict[str, Position] = field(default_factory=dict)
    movements: list[Movement] = field(default_factory=list)

    def position(self, sku: str) -> Position:
        return self.positions.get(sku, Position(sku))

    def _keep(self, m: Movement) -> Movement:
        self.positions[m.sku] = m.after
        self.movements.append(m)
        return m

    def receive(self, sku: str, ref: str, units: int, value_minor: int) -> Movement:
        return self._keep(receive(self.position(sku), ref, units, value_minor))

    def issue(self, sku: str, ref: str, units: int) -> Movement:
        return self._keep(issue(self.position(sku), ref, units))

    def adjust(self, sku: str, ref: str, units: int, value_minor: int = 0) -> Movement:
        return self._keep(adjust(self.position(sku), ref, units, value_minor))

    def still_on_hand(self, receipt: Movement) -> Fraction:
        at = self.movements.index(receipt)
        outs = [(m.before.on_hand, m.after.on_hand) for m in self.movements[at + 1:]
                if m.sku == receipt.sku and m.units < 0]
        return remaining(receipt.units, outs)

    def true_up(self, receipt: Movement, ref: str, share_minor: int) -> Movement:
        return self._keep(true_up(self.position(receipt.sku), ref, share_minor, receipt.units,
                                  self.still_on_hand(receipt)))


# ---------------------------------------------------------------- the same stock, other methods

@dataclass(frozen=True)
class Method:
    name: str
    cogs_minor: int             # what the units sold cost
    ending_units: int
    ending_minor: int           # what the units left are carried at
    variance_minor: int = 0     # standard cost only: actual minus standard, to the P&L

    @property
    def unit_cost(self) -> Decimal:
        return Position("", self.ending_units, self.ending_minor).unit_cost


def weighted(events: Sequence[tuple]) -> Method:
    """events: ("in", units, value_minor) or ("out", units), in order."""
    pos, cogs = Position("x"), 0
    for e in events:
        m = receive(pos, "", e[1], e[2]) if e[0] == "in" else issue(pos, "", e[1])
        cogs -= m.value_minor if e[0] == "out" else 0
        pos = m.after
    return Method("weighted average", cogs, pos.on_hand, pos.value_minor)


def fifo(events: Sequence[tuple]) -> Method:
    """First in, first out: each sale takes the oldest layer's units at that layer's cost."""
    layers: list[list[int]] = []            # [units, value_minor]
    cogs = 0
    for e in events:
        if e[0] == "in":
            layers.append([e[1], e[2]])
            continue
        want = e[1]
        if want > sum(u for u, _ in layers):
            raise Refused(f"issuing {want}, {sum(u for u, _ in layers)} on hand")
        while want:
            units, value = layers[0]
            take = min(want, units)
            cost = value if take == units else share_half_even(value, take, units)
            cogs += cost
            want -= take
            if take == units:
                layers.pop(0)
            else:
                layers[0] = [units - take, value - cost]
    return Method("FIFO", cogs, sum(u for u, _ in layers), sum(v for _, v in layers))


def standard(events: Sequence[tuple], standard_minor: int) -> Method:
    """A fixed cost per unit set in advance; receipts' differences go to a variance account."""
    on_hand, cogs, variance = 0, 0, 0
    for e in events:
        if e[0] == "in":
            on_hand += e[1]
            variance += e[2] - e[1] * standard_minor
        else:
            if e[1] > on_hand:
                raise Refused(f"issuing {e[1]}, {on_hand} on hand")
            on_hand -= e[1]
            cogs += e[1] * standard_minor
    return Method("standard", cogs, on_hand, on_hand * standard_minor, variance)
