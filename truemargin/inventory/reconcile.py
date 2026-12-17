"""Book stock against the warehouse's count, shrink, and a cycle-count plan (day 15). Pure Python.

The book is TrueMargin's: units on hand per SKU in inventory.sku_cost, moved only by receipts,
issues and adjustments (day 14). The warehouse's count is Cin7 Core's stock on hand per SKU,
location and bin. They are compared on the same terms:

  * Units in a damage bin (QUARANTINE, DAMAGED, DMG) are on the warehouse's shelf but not in the
    book: day 14 values only accepted units and keeps the damaged ones' cost in quarantine until
    the claim settles. So they are counted apart, never as a difference.
  * Allocated units (picked for an order that has not shipped) are still on hand on both sides.
  * The book has one number per SKU; the warehouse has one per location. A transfer between two
    locations changes neither total. Locations are reported, not compared.

A difference is not a loss until it survives a day. The warehouse ships an order today and tells
Shopify tomorrow morning, so for one night the book is ahead of the shelf. Each night therefore
looks twice: a first look at tonight's count (differences stay *pending*), and a second look at
the previous count against the book as it stands now, when everything dated that day has had a
day to arrive. Only a difference that is still there on the second look is *confirmed* and goes to
a person. One that went away was timing (*cleared*).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from truemargin.inventory.stock import StockLevel
from truemargin.inventory.wac import share_half_even
from truemargin.receiving.receipt import DAMAGE_BINS

MATCHED, PENDING, CLEARED, DIFFERENCE, UNKNOWN = "matched", "pending", "cleared", "difference", "unknown_sku"
STATUSES = (MATCHED, PENDING, CLEARED, DIFFERENCE, UNKNOWN)
FIRST_LOOK, CONFIRM = "first_look", "confirm"


@dataclass(frozen=True)
class Book:
    """The book's position for one SKU as of the end of a business day."""
    sku: str
    on_hand: int
    value_minor: int


@dataclass(frozen=True)
class Line:
    sku: str
    counted: int                       # warehouse, outside damage bins, every location
    quarantine: int                    # warehouse, in damage bins
    book: int | None                   # None: TrueMargin has no such SKU
    book_value_minor: int = 0
    by_location: dict[str, int] = field(default_factory=dict)

    @property
    def known(self) -> bool:
        return self.book is not None

    @property
    def difference(self) -> int:
        return self.counted - (self.book or 0)

    @property
    def value_minor(self) -> int:
        """The difference at the book's average cost, half-even to the cent; 0 with no average."""
        if not self.book or self.difference == 0:
            return 0
        return share_half_even(self.book_value_minor, abs(self.difference), self.book)


def is_damage_bin(bin_: str) -> bool:
    return bin_.strip().upper() in DAMAGE_BINS


def compare(levels: list[StockLevel], books: dict[str, Book], known_skus: set[str]) -> list[Line]:
    """One line per SKU that the warehouse holds or the book carries.

    `known_skus` are the SKUs in TrueMargin's item master: one of those with no book position is
    simply at zero (never received); a SKU in neither is unknown to the books."""
    counted: dict[str, int] = {}
    quarantine: dict[str, int] = {}
    by_location: dict[str, dict[str, int]] = {}
    for s in levels:
        if is_damage_bin(s.bin):
            quarantine[s.sku] = quarantine.get(s.sku, 0) + s.on_hand
            continue
        counted[s.sku] = counted.get(s.sku, 0) + s.on_hand
        loc = by_location.setdefault(s.sku, {})
        loc[s.location] = loc.get(s.location, 0) + s.on_hand
    skus = set(counted) | set(quarantine) | {k for k, b in books.items() if b.on_hand > 0}
    out = []
    for sku in sorted(skus):
        b = books.get(sku)
        known = b is not None or sku in known_skus
        out.append(Line(sku=sku, counted=counted.get(sku, 0), quarantine=quarantine.get(sku, 0),
                        book=(b.on_hand if b else 0) if known else None,
                        book_value_minor=b.value_minor if b else 0,
                        by_location=dict(sorted(by_location.get(sku, {}).items()))))
    return out


def first_look(line: Line) -> str:
    return MATCHED if line.difference == 0 and line.known else PENDING


def confirm(line: Line, earlier: str | None) -> str:
    """The second look at a count, with the book caught up. `earlier` is its first look's status."""
    if line.difference == 0 and line.known:
        return CLEARED if earlier == PENDING else MATCHED
    return DIFFERENCE if line.known else UNKNOWN


def raises(status: str) -> bool:
    return status in (DIFFERENCE, UNKNOWN)


# ---------------------------------------------------------------- shrink

def shrink_rate(lost_minor: int, inventory_minor: int) -> Decimal:
    """Shrink as a percent of the inventory it came out of, to two decimals (0.50 means 0.5%)."""
    if inventory_minor <= 0:
        return Decimal("0.00")
    return (Decimal(lost_minor) * 100 / Decimal(inventory_minor)).quantize(Decimal("0.01"), ROUND_HALF_EVEN)


# ---------------------------------------------------------------- cycle counts

COUNTS_PER_YEAR = {"A": 12, "B": 4, "C": 2}
A_SHARE, B_SHARE = Decimal("0.80"), Decimal("0.95")


@dataclass(frozen=True)
class CountClass:
    sku: str
    annual_value_minor: int
    share: Decimal          # of the total annual value, 0..1
    abc: str
    counts_per_year: int

    @property
    def every_weeks(self) -> int:
        return 52 // self.counts_per_year


def abc(annual_value_minor: dict[str, int]) -> list[CountClass]:
    """ABC by annual usage value (units sold a year x average cost), biggest first.

    A SKU is A while the running total down to it is at most 80% of the whole, B up to 95%, C after.
    The biggest SKU is always A. Ties go by SKU so the plan does not change between runs."""
    total = sum(annual_value_minor.values())
    out, running = [], 0
    for i, (sku, v) in enumerate(sorted(annual_value_minor.items(), key=lambda kv: (-kv[1], kv[0]))):
        running += v
        cum = Decimal(running) / total if total else Decimal(1)
        cls = "A" if i == 0 or cum <= A_SHARE else "B" if cum <= B_SHARE else "C"
        out.append(CountClass(sku, v, (Decimal(v) / total).quantize(Decimal("0.0001")) if total else Decimal(0),
                              cls, COUNTS_PER_YEAR[cls]))
    return out


def schedule(classes: list[CountClass], start: date, weeks: int = 13,
             count_now: set[str] | frozenset[str] = frozenset()) -> list[dict]:
    """Which SKUs to count in which week, from `start` (a Monday).

    Each class has an interval (A every 4 weeks, B every 13, C every 26). SKUs of a class are
    staggered so they do not all fall in one week. A SKU with an open stock difference is counted
    in the first week whatever its class."""
    if start.weekday() != 0:
        raise ValueError("a count plan starts on a Monday")
    offset: dict[str, int] = {}
    in_class: dict[str, int] = {}
    for c in classes:
        offset[c.sku] = in_class.get(c.abc, 0) % c.every_weeks
        in_class[c.abc] = in_class.get(c.abc, 0) + 1
    plan = []
    for w in range(weeks):
        skus = {c.sku for c in classes if (w - offset[c.sku]) % c.every_weeks == 0}
        if w == 0:
            skus |= set(count_now)
        if skus:
            plan.append({"week": (start + timedelta(weeks=w)).isoformat(), "skus": sorted(skus)})
    return plan
