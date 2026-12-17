"""Estimate against the broker's 7501: what differs, on which line, and why.

Lines are matched on the goods' HTS number, summed on each side (a broker puts each number
of an invoice on one 7501 line; the estimate prices each PO line). Every difference is named by its cause so the
controller can see what happened without redoing the arithmetic:

* ``classification``: the broker entered the goods under a number we didn't estimate (or the
  other way round). The rate behind it may be entirely different.
* ``rates``: same number, different rates applied (an action started or ended, an exclusion).
* ``value``: same rates on a different entered value, usually because the broker converted the
  yuan at CBP's certified rate for the export date and the estimate used the ECB rate.
* ``mpf`` / ``hmf``: the fees on the entry.

Nothing here decides whether a difference is acceptable. Duty is a compliance matter: every
difference goes to the controller, however small (PLAN.md, decision rights).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from truemargin.duty.entry_summary import EntrySummary, SummaryLine
from truemargin.duty.estimate import DutyEstimate, LineDuty, duty_on
from truemargin.duty.rates import NotAdValorem, ad_valorem
from truemargin.money import Money

USD = "USD"


@dataclass(frozen=True)
class Difference:
    kind: str                 # classification | rates | value | mpf | hmf
    htsno: str | None
    message: str
    estimate: str | None
    actual: str | None
    amount: Money             # actual minus estimate, in what the difference moves (duty or fee)

    def key(self, entry_number: str) -> str:
        return f"duty:{entry_number}:{self.htsno or 'entry'}:{self.kind}"

    def as_dict(self) -> dict:
        return {"kind": self.kind, "htsno": self.htsno, "message": self.message, "estimate": self.estimate,
                "actual": self.actual, "amount": str(self.amount.as_decimal())}


@dataclass
class Comparison:
    entry_number: str
    estimated_total: Money
    actual_total: Money
    differences: list[Difference] = field(default_factory=list)

    @property
    def difference(self) -> Money:
        return self.actual_total - self.estimated_total

    @property
    def matches(self) -> bool:
        return not self.differences   # cents of per-line rounding are shown in `difference`, not raised

    def as_dict(self) -> dict:
        return {"entryNumber": self.entry_number, "estimatedTotal": str(self.estimated_total.as_decimal()),
                "actualTotal": str(self.actual_total.as_decimal()),
                "difference": str(self.difference.as_decimal()), "matches": self.matches,
                "differences": [d.as_dict() for d in self.differences]}


def _rates(applied) -> str:
    return " + ".join(f"{n} {r}" for n, r in applied)


@dataclass
class _Side:
    """Everything one side has under one goods number: brokers put each HTS number of an
    invoice on one 7501 line, while the estimate prices each PO line."""
    htsno: str
    description: str = ""
    lines: list = field(default_factory=list)
    rates: set = field(default_factory=set)
    value: Money = field(default_factory=lambda: Money.zero(USD))
    duty: Money = field(default_factory=lambda: Money.zero(USD))

    def label(self) -> str:
        return _rates(sorted(self.rates))


def _by_number(est: list[LineDuty], act: list[SummaryLine]) -> tuple[dict[str, _Side], dict[str, _Side]]:
    left: dict[str, _Side] = {}
    for ln in est:
        s = left.setdefault(ln.htsno, _Side(ln.htsno, ln.description))
        s.lines.append(ln.line_no)
        s.rates.update((a.number, a.rate) for a, _ in ln.applied)
        s.value, s.duty = s.value + ln.entered_value, s.duty + ln.duty
    right: dict[str, _Side] = {}
    for ln in act:
        s = right.setdefault(ln.htsno, _Side(ln.htsno, ln.description))
        s.lines.append(ln.line_no)
        s.rates.update((t.number, t.rate) for t in ln.tariffs)
        s.value, s.duty = s.value + ln.entered_value, s.duty + ln.duty
    return left, right


def _on_total(side: _Side) -> Money:
    """Each rate on the summed value, as the broker computes it on one 7501 line. The estimate
    rounds each PO line separately, so the same rates on the same total can differ by cents."""
    total = Money.zero(USD)
    for _, rate in side.rates:
        try:
            total = total + duty_on(side.value, ad_valorem(rate))
        except NotAdValorem:
            return Money(-1, USD)
    return total


def compare(estimate: DutyEstimate, actual: EntrySummary) -> Comparison:
    out = Comparison(actual.entry_number, estimate.total, actual.total)
    est, act = _by_number(estimate.lines, list(actual.lines))
    for n in sorted(est.keys() & act.keys()):
        e, a = est[n], act[n]
        if e.rates != a.rates:
            out.differences.append(Difference(
                "rates", n, f"{n}: estimated {e.label()}, entered {a.label()}", e.label(), a.label(), a.duty - e.duty))
        elif e.value != a.value:
            out.differences.append(Difference(
                "value", n,
                f"{n}: entered value {a.value} against {e.value} estimated "
                f"(the broker's exchange rate or a changed invoice)",
                str(e.value.as_decimal()), str(a.value.as_decimal()), a.duty - e.duty))
        elif e.duty != a.duty and _on_total(a) != a.duty:
            out.differences.append(Difference(
                "rates", n, f"{n}: same rates and value, duty {a.duty} against {e.duty} estimated",
                str(e.duty.as_decimal()), str(a.duty.as_decimal()), a.duty - e.duty))
    for n in sorted(act.keys() - est.keys()):
        a = act[n]
        out.differences.append(Difference(
            "classification", n,
            f"the broker entered {a.description or 'goods'} (line {', '.join(map(str, a.lines))}) under {n}, "
            f"which the estimate doesn't have", None, a.label(), a.duty))
    for n in sorted(est.keys() - act.keys()):
        e = est[n]
        out.differences.append(Difference(
            "classification", n, f"{n} ({e.description}) was estimated but is not on the entry",
            e.label(), None, Money.zero(USD) - e.duty))
    for kind, est_fee, act_fee in (("mpf", estimate.mpf, actual.mpf), ("hmf", estimate.hmf, actual.hmf)):
        if est_fee != act_fee:
            out.differences.append(Difference(kind, None, f"{kind.upper()} {act_fee} against {est_fee} estimated",
                                              str(est_fee.as_decimal()), str(act_fee.as_decimal()),
                                              act_fee - est_fee))
    return out
