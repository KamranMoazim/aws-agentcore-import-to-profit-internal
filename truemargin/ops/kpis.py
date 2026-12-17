"""The five numbers an importer's ops lead watches, as pure functions.

    landed cost % of FOB    what freight, duty and fees added to the goods, per shipment,
                            at departure (estimate) and now (bills in where they are)
    days on water           loaded on board to discharged, per container, against the lane
    exceptions per supplier by type, owner and age, and the ones that keep coming back
    auto-resolve rate       how much the system closed alone, and how much of the daily
                            fleet cap it used
    margin movement         estimated vs final contribution per order and per month, with the
                            part a cost true-up moved kept apart from refunds

Money is integer cents, percentages are Decimal with two places, days are Decimal with one.
Every function takes plain rows, so the same code runs on the running example, on the
hand-written history fixture and on what db/ops_kpi_repo.py reads from Aurora.

The bands in HEALTH are a teaching model for a small importer of home goods from South China
to the US East Coast, all-water, FOB. They are not advice; every importer should set its own
from a year of its own shipments.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Iterable, Mapping

from truemargin.exceptions import aging
from truemargin.logistics.milestones import Milestone, Track
from truemargin.exceptions.lifecycle import DECISION_RIGHTS
from truemargin.triage.decision_rights import FLEET_CAP_USD_MINOR

CENT = Decimal("0.01")
TENTH = Decimal("0.1")


def pct(part: int, whole: int) -> Decimal:
    """part / whole as a percentage with two places. A zero whole has no percentage."""
    if whole == 0:
        raise ValueError("a percentage of zero is undefined")
    return (Decimal(part) * 100 / Decimal(whole)).quantize(CENT, ROUND_HALF_UP)


# ---------------------------------------------------------------- health bands

@dataclass(frozen=True)
class Band:
    """watch_at <= value < bad_at is 'watch'; value >= bad_at is 'unhealthy'. `higher_is_worse`
    False flips it (a low auto-resolve rate is the worry)."""
    watch_at: Decimal
    bad_at: Decimal
    higher_is_worse: bool = True
    unit: str = ""

    def grade(self, value: Decimal | int | None) -> str:
        if value is None:
            return "unknown"
        v = Decimal(value)
        if not self.higher_is_worse:
            v, watch, bad = -v, -self.watch_at, -self.bad_at
        else:
            watch, bad = self.watch_at, self.bad_at
        if v >= bad:
            return "unhealthy"
        if v >= watch:
            return "watch"
        return "healthy"


HEALTH: dict[str, Band] = {
    # how far the landed cost % moved from the departure estimate once bills came in, in points
    "landed_cost_jump_points": Band(Decimal("2"), Decimal("5"), unit="points"),
    # a shipment's landed cost % against the trailing average of the same lane, in points
    "landed_cost_vs_trailing_points": Band(Decimal("3"), Decimal("6"), unit="points"),
    # days on water over the lane's median
    "days_over_lane_median": Band(Decimal("4"), Decimal("8"), unit="days"),
    # exceptions per shipment for one supplier
    "exceptions_per_shipment": Band(Decimal("2"), Decimal("4"), unit="per shipment"),
    # the same exception type for one supplier on this many shipments in the window
    "repeat_shipments": Band(Decimal("2"), Decimal("3"), unit="shipments"),
    # share of decided exceptions the system closed alone; too low and too high both matter
    "auto_resolve_rate_low": Band(Decimal("15"), Decimal("5"), higher_is_worse=False, unit="%"),
    "auto_resolve_rate_high": Band(Decimal("50"), Decimal("65"), unit="%"),
    # share of the $1,000 daily fleet cap used in one New York day
    "fleet_cap_used": Band(Decimal("60"), Decimal("80"), unit="%"),
    # contribution moved by cost true-ups, as % of the estimated contribution, for a month
    "margin_moved": Band(Decimal("1"), Decimal("3"), unit="% (absolute)"),
}


def grade(kpi: str, value: Decimal | int | None) -> str:
    return HEALTH[kpi].grade(value)


# ---------------------------------------------------------------- landed cost % of FOB

@dataclass(frozen=True)
class ShipmentCosts:
    """What one shipment's goods cost at FOB, and what got added on top, in USD cents.

    `estimated` is the departure accrual per component. `billed` is what bills have said so far,
    and `open_accrual` what is still accrued and not yet billed. Until a component's bill comes,
    the estimate stands in for it: now = billed + open accrual.
    """
    shipment_ref: str
    fob_minor: int
    estimated: Mapping[str, int]
    billed: Mapping[str, int] = field(default_factory=dict)
    open_accrual: Mapping[str, int] | None = None
    final: bool = False

    def now(self) -> dict[str, int]:
        comps = set(self.estimated) | set(self.billed)
        if self.open_accrual is None:      # no ledger view: billed replaces the estimate per component
            return {c: self.billed[c] if c in self.billed else self.estimated.get(c, 0) for c in comps}
        return {c: self.billed.get(c, 0) + self.open_accrual.get(c, 0) for c in comps}


@dataclass(frozen=True)
class LandedCostPct:
    shipment_ref: str
    fob_minor: int
    estimated_minor: int
    now_minor: int
    estimated_pct: Decimal
    now_pct: Decimal
    jump_points: Decimal
    by_component_pct: dict[str, Decimal]
    final: bool

    @property
    def grade(self) -> str:
        return grade("landed_cost_jump_points", abs(self.jump_points))


def landed_cost_pct(c: ShipmentCosts) -> LandedCostPct:
    if c.fob_minor <= 0:
        raise ValueError(f"{c.shipment_ref}: no FOB value on the books yet")
    est = sum(c.estimated.values())
    now_parts = c.now()
    now = sum(now_parts.values())
    est_pct, now_pct = pct(est, c.fob_minor), pct(now, c.fob_minor)
    return LandedCostPct(c.shipment_ref, c.fob_minor, est, now, est_pct, now_pct, now_pct - est_pct,
                         {k: pct(v, c.fob_minor) for k, v in sorted(now_parts.items())}, c.final)


def vs_trailing(current: LandedCostPct, earlier: Iterable[LandedCostPct]) -> Decimal | None:
    """Points above (or below) the average now% of earlier final shipments on the lane."""
    done = [e.now_pct for e in earlier if e.final and e.shipment_ref != current.shipment_ref]
    if not done:
        return None
    avg = (sum(done) / len(done)).quantize(CENT, ROUND_HALF_UP)
    return current.now_pct - avg


# ---------------------------------------------------------------- days on water

@dataclass(frozen=True)
class Voyage:
    container: str
    loaded_at: datetime | None
    discharged_at: datetime | None
    days: Decimal | None
    transshipments: tuple[str, ...]


def days_between(start: datetime, end: datetime) -> Decimal:
    if end < start:
        raise ValueError("discharged before it was loaded")
    return (Decimal((end - start).total_seconds()) / Decimal(86400)).quantize(TENTH, ROUND_HALF_UP)


def voyage(container: str, track: Track) -> Voyage:
    """Days on water from the container's own events. A milestone only implied by a later one
    has no time, so the days are unknown rather than guessed."""
    reached = track.reached()
    loaded = reached.get(Milestone.LOADED)
    discharged = reached.get(Milestone.DISCHARGED)
    la = loaded.at if loaded and not loaded.implied else None
    da = discharged.at if discharged and not discharged.implied else None
    ports = tuple(dict.fromkeys(e.locode or "?" for e in track.side_events()
                                if e.code == "transshipment_discharged"))
    return Voyage(container, la, da, days_between(la, da) if la and da else None, ports)


def shipment_days(voyages: list[Voyage]) -> Decimal | None:
    """A shipment is on the water until its last container is off the ship."""
    known = [v.days for v in voyages if v.days is not None]
    return max(known) if len(known) == len(voyages) and known else None


def lane_median(days: Iterable[Decimal]) -> Decimal | None:
    d = sorted(days)
    return Decimal(median(d)).quantize(TENTH, ROUND_HALF_UP) if d else None


# ---------------------------------------------------------------- exceptions per supplier

REPEAT_SHIPMENTS = 3            # the same type on this many shipments is a process, not bad luck
UNASSIGNED = "(no supplier)"


def _occurrence(row: Mapping) -> str:
    """What one 'time' is for a repeat: the shipment, else the PO, else the exception itself."""
    return row.get("shipment_ref") or row.get("po_number") or row["exception_key"]


@dataclass
class SupplierExceptions:
    supplier: str
    raised: int = 0
    open: int = 0
    shipments: set = field(default_factory=set)
    by_type: Counter = field(default_factory=Counter)
    by_owner: Counter = field(default_factory=Counter)
    open_by_age: Counter = field(default_factory=Counter)
    reopened: int = 0
    repeats: dict[str, int] = field(default_factory=dict)       # type -> shipments it came back on

    @property
    def per_shipment(self) -> Decimal:
        return (Decimal(self.raised) / max(len(self.shipments), 1)).quantize(CENT, ROUND_HALF_UP)

    @property
    def grade(self) -> str:
        worst = max((grade("repeat_shipments", n) for n in self.repeats.values()),
                    key=["unknown", "healthy", "watch", "unhealthy"].index, default="healthy")
        per = grade("exceptions_per_shipment", self.per_shipment)
        return max(worst, per, key=["unknown", "healthy", "watch", "unhealthy"].index)


def exceptions_by_supplier(rows: Iterable[Mapping], now: datetime, *,
                           shipments_of: Mapping[str, set] | None = None) -> dict[str, SupplierExceptions]:
    """rows: ops.exception rows plus `reopened` (count of reopen events). Dismissed duplicates
    are left out: a second copy of a document is not a second problem. A repeat counts only
    exceptions a person had to decide: closing inside tolerance is noise, not a pattern.

    `shipments_of` gives the shipments a supplier had in the window, so a supplier with one
    exception on each of its four shipments reads 1.0, not 1.0 per *problem* shipment."""
    out: dict[str, SupplierExceptions] = {}
    seen: dict[tuple[str, str], set] = defaultdict(set)
    for r in rows:
        if r.get("status") == "dismissed" and r.get("resolution") == "duplicate":
            continue
        sup = r.get("supplier_code") or UNASSIGNED
        s = out.setdefault(sup, SupplierExceptions(sup))
        s.raised += 1
        occ = _occurrence(r)
        s.shipments.add(occ)
        s.by_type[r["type"]] += 1
        s.by_owner[r["owner_role"]] += 1
        s.reopened += int(r.get("reopened") or 0)
        if r["status"] not in ("resolved", "dismissed"):
            s.open += 1
            s.open_by_age[aging.bucket(aging.business_seconds(aging.as_utc(r["raised_at"]), now))] += 1
        if not is_auto(r):            # inside tolerance is noise, not a pattern
            seen[(sup, r["type"])].add(occ)
    for (sup, typ), occs in seen.items():
        if len(occs) >= REPEAT_SHIPMENTS - 1:
            out[sup].repeats[typ] = len(occs)
    if shipments_of:
        for sup, s in out.items():
            s.shipments |= set(shipments_of.get(sup, ()))
    return out


# ---------------------------------------------------------------- auto-resolve rate and the fleet cap

FLEET_CAP_MINOR = FLEET_CAP_USD_MINOR    # day 23: $1,000 a day auto-resolved across all agents
# Who counts as "the system decided alone": day 23 settles inside the decision rights as
# system:decision-rights; agents never resolve (day 21's lifecycle refuses it).
AUTO_RESOLVERS = (DECISION_RIGHTS,)
WENT_AWAY = ("cleared_by_rematch",)      # a recount made the variance vanish: nobody decided


def is_auto(row: Mapping) -> bool:
    return (row.get("status") == "resolved" and row.get("resolution") not in WENT_AWAY
            and str(row.get("resolved_by") or "").startswith(AUTO_RESOLVERS))


@dataclass(frozen=True)
class AutoResolve:
    decided: int                  # resolved or dismissed by someone (person or system), in the window
    auto: int
    went_away: int
    rate_pct: Decimal | None
    cap_used_by_day: dict[date, int]        # New York date -> USD cents auto-resolved that day

    def cap_pct(self, day: date) -> Decimal:
        return pct(self.cap_used_by_day.get(day, 0), FLEET_CAP_MINOR)

    @property
    def peak_day(self) -> tuple[date, Decimal] | None:
        if not self.cap_used_by_day:
            return None
        day = max(self.cap_used_by_day, key=lambda d: (self.cap_used_by_day[d], d))
        return day, self.cap_pct(day)

    @property
    def grade(self) -> str:
        if self.rate_pct is None:
            return "unknown"
        low, high = grade("auto_resolve_rate_low", self.rate_pct), grade("auto_resolve_rate_high", self.rate_pct)
        order = ["unknown", "healthy", "watch", "unhealthy"]
        return max(low, high, key=order.index)


def auto_resolve(rows: Iterable[Mapping], start: datetime, end: datetime) -> AutoResolve:
    """Rows closed in [start, end). `amount_usd_minor` is the money at risk in USD cents (the
    repository converts yuan at the ECB rate of the day it was resolved)."""
    decided = auto = gone = 0
    cap: dict[date, int] = defaultdict(int)
    for r in rows:
        if r.get("status") not in ("resolved", "dismissed") or r.get("resolved_at") is None:
            continue
        at = aging.as_utc(r["resolved_at"])
        if not (start <= at < end):
            continue
        if r.get("resolution") in WENT_AWAY:
            gone += 1
            continue
        decided += 1
        if is_auto(r):
            auto += 1
            cap[aging.to_local(at).date()] += int(r.get("amount_usd_minor") or 0)
    return AutoResolve(decided, auto, gone, pct(auto, decided) if decided else None, dict(cap))


# ---------------------------------------------------------------- margin movement

@dataclass(frozen=True)
class OrderMovement:
    order_id: str
    name: str
    period: str                   # 'YYYY-MM' of the sale, New York time
    at_sale_minor: int
    now_minor: int
    by_true_up_minor: int         # what bills landing after the sale moved
    by_refund_minor: int
    sold_after_final: bool        # the first margin was already final: nothing to move


@dataclass(frozen=True)
class PeriodMovement:
    period: str
    orders: int
    estimated_minor: int          # contribution at sale, for orders sold on estimates
    moved_minor: int              # by true-ups only
    refunds_minor: int
    still_estimated: int          # orders whose latest margin is still an estimate
    moved_pct: Decimal | None

    @property
    def grade(self) -> str:
        return grade("margin_moved", abs(self.moved_pct) if self.moved_pct is not None else None)


def order_movement(order_id: str, name: str, sold_at: datetime, versions: list[Mapping]) -> OrderMovement:
    """versions: sales.order_margin rows of one order, any order; each has version, kind, cause,
    contribution_minor."""
    vs = sorted(versions, key=lambda v: v["version"])
    if not vs or vs[0]["cause"] != "sale":
        raise ValueError(f"{name}: the first margin version must be the sale")
    moved = {"true_up": 0, "refund": 0}
    for before, after in zip(vs, vs[1:]):
        moved[after["cause"]] += int(after["contribution_minor"]) - int(before["contribution_minor"])
    local = aging.to_local(aging.as_utc(sold_at))
    return OrderMovement(order_id, name, f"{local:%Y-%m}", int(vs[0]["contribution_minor"]),
                         int(vs[-1]["contribution_minor"]), moved["true_up"], moved["refund"],
                         vs[0]["kind"] == "final")


def margin_by_period(orders: Iterable[OrderMovement], *, latest_kind: Mapping[str, str] | None = None
                     ) -> list[PeriodMovement]:
    by: dict[str, list[OrderMovement]] = defaultdict(list)
    for o in orders:
        by[o.period].append(o)
    out = []
    for period in sorted(by):
        os_ = by[period]
        est = [o for o in os_ if not o.sold_after_final]
        est_total = sum(o.at_sale_minor for o in est)
        moved = sum(o.by_true_up_minor for o in est)
        still = sum(1 for o in os_ if (latest_kind or {}).get(o.order_id) == "estimated")
        out.append(PeriodMovement(period, len(os_), est_total, moved, sum(o.by_refund_minor for o in os_),
                                  still, pct(moved, est_total) if est_total else None))
    return out
