"""Read the broker's entry summary (CBP Form 7501) from BDA's fields.

The 7501 prints one row per HTSUS number. A line of goods with a Section 301 duty takes two
rows: the chapter 99 number with its rate and duty, then the HTS number with the entered value,
its own rate and duty. Both rows carry the same line number (block 27). We group the rows back
into lines and check the form's arithmetic before anything is compared or booked:

* every rate times the line's entered value is the duty shown, to the cent;
* the line duties add up to block 37, MPF plus HMF to block 39, and 37 + 39 to block 40;
* the entered values add up to the total entered value.

Dates on a federal form are MM/DD/YYYY by the form's own convention, so that format is read
here (unlike a factory invoice, where 03/10/2026 is refused as ambiguous).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from truemargin.bda import Extraction
from truemargin.duty.estimate import duty_on
from truemargin.duty.fees import HMF_PERCENT, percent_of
from truemargin.duty.rates import HTS10, NotAdValorem, ad_valorem
from truemargin.invoices import Check, parse_amount
from truemargin.money import Money

ENTRY_NUMBER = re.compile(r"^([A-Z0-9]{3})-?(\d{7})-?(\d)$")
CH99 = re.compile(r"^99\d{2}\.\d{2}\.\d{2}$")
USD = "USD"


@dataclass(frozen=True)
class Tariff:
    number: str            # 10-digit HTS or 8-digit chapter 99 number
    rate: str
    duty: Money


@dataclass(frozen=True)
class SummaryLine:
    line_no: int
    description: str
    htsno: str             # the goods' own 10-digit number
    entered_value: Money
    tariffs: tuple[Tariff, ...]

    @property
    def duty(self) -> Money:
        return sum((t.duty for t in self.tariffs), Money.zero(USD))

    def as_dict(self) -> dict:
        return {"lineNo": self.line_no, "description": self.description, "htsno": self.htsno,
                "enteredValue": str(self.entered_value.as_decimal()), "duty": str(self.duty.as_decimal()),
                "tariffs": [{"number": t.number, "rate": t.rate, "duty": str(t.duty.as_decimal())}
                            for t in self.tariffs]}


@dataclass(frozen=True)
class EntrySummary:
    entry_number: str
    entry_type: str
    summary_date: date | None
    entry_date: date
    port_code: str
    bl_number: str
    reference: str
    country_of_origin: str
    export_date: date | None
    lines: tuple[SummaryLine, ...]
    entered_value: Money
    duty: Money
    mpf: Money
    hmf: Money
    total: Money

    def as_dict(self) -> dict:
        return {"entryNumber": self.entry_number, "entryType": self.entry_type,
                "summaryDate": self.summary_date.isoformat() if self.summary_date else None,
                "entryDate": self.entry_date.isoformat(), "portCode": self.port_code, "blNumber": self.bl_number,
                "reference": self.reference, "countryOfOrigin": self.country_of_origin,
                "exportDate": self.export_date.isoformat() if self.export_date else None,
                "enteredValue": str(self.entered_value.as_decimal()), "duty": str(self.duty.as_decimal()),
                "mpf": str(self.mpf.as_decimal()), "hmf": str(self.hmf.as_decimal()),
                "total": str(self.total.as_decimal()), "lines": [ln.as_dict() for ln in self.lines]}


@dataclass
class Parsed:
    summary: EntrySummary | None
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.summary is not None and not any(c.severity == "error" for c in self.checks)


def form_date(text: str | None) -> date | None:
    if not text or not text.strip():
        return None
    t = text.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"date {text!r} is not MM/DD/YYYY")


def entry_number(text: str | None) -> str | None:
    m = ENTRY_NUMBER.match((text or "").strip().upper().replace(" ", ""))
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def _number(raw: str | None) -> str:
    digits = re.sub(r"[^\d]", "", raw or "")
    if len(digits) == 10:
        return f"{digits[:4]}.{digits[4:6]}.{digits[6:]}"
    if len(digits) == 8 and digits.startswith("99"):
        return f"{digits[:4]}.{digits[4:6]}.{digits[6:]}"
    return (raw or "").strip()


def from_extraction(ex: Extraction) -> Parsed:
    checks: list[Check] = []

    def usd(path: str, raw: str | None, required: bool = True) -> Money | None:
        try:
            amt = parse_amount(raw)
        except ValueError as e:
            checks.append(Check("unreadable_amount", "error", f"{path}: {e}", path))
            return None
        if amt is None:
            if required:
                checks.append(Check("missing_field", "error", f"{path} was not found", path))
            return None
        try:
            return Money.of(amt, USD)
        except ValueError as e:
            checks.append(Check("unreadable_amount", "error", f"{path}: {e}", path))
            return None

    def day(path: str, required: bool = False) -> date | None:
        try:
            d = form_date(ex.get(path))
        except ValueError as e:
            checks.append(Check("unreadable_date", "error" if required else "warning", str(e), path))
            return None
        if d is None and required:
            checks.append(Check("missing_field", "error", f"{path} was not found", path))
        return d

    number = entry_number(ex.get("entry_number"))
    if number is None:
        checks.append(Check("bad_entry_number", "error",
                            f"entry number {ex.get('entry_number')!r} is not a filer code and 8 digits",
                            "entry_number"))
    entry_type = (ex.get("entry_type") or "").strip()
    if entry_type and entry_type != "01":
        checks.append(Check("not_a_consumption_entry", "warning",
                            f"entry type {entry_type} is not 01 (consumption); only 01 is booked automatically",
                            "entry_type"))
    entry_day = day("entry_date", required=True)
    summary_day = day("summary_date")
    export_day = day("export_date")

    # group the rows back into lines
    grouped: dict[int, list[tuple[int, dict]]] = {}
    for i, row in enumerate(ex.items("tariff_rows")):
        try:
            ln = int(re.sub(r"\D", "", row.get("line_number") or "") or "0")
        except ValueError:
            ln = 0
        if ln <= 0:
            checks.append(Check("no_line_number", "error", f"tariff row {i + 1} has no line number",
                                f"tariff_rows[{i}].line_number"))
            continue
        grouped.setdefault(ln, []).append((i, row))
    if not grouped:
        checks.append(Check("no_lines", "error", "no entry lines were found", "tariff_rows"))

    lines: list[SummaryLine] = []
    for ln_no in sorted(grouped):
        rows = grouped[ln_no]
        tariffs: list[Tariff] = []
        goods: list[str] = []
        value: Money | None = None
        description = ""
        bad = False
        for i, row in rows:
            base = f"tariff_rows[{i}]"
            num = _number(row.get("hts_number"))
            if not (HTS10.match(num) or CH99.match(num)):
                checks.append(Check("bad_hts_number", "error", f"line {ln_no}: {row.get('hts_number')!r} is not an "
                                    "HTS or chapter 99 number", f"{base}.hts_number"))
                bad = True
                continue
            if HTS10.match(num):
                goods.append(num)
            v = usd(f"{base}.entered_value", row.get("entered_value"), required=False)
            if v is not None:
                value = v if value is None else value + v
            description = description or (row.get("description") or "").strip()
            duty = usd(f"{base}.duty", row.get("duty"), required=False) or Money.zero(USD)
            tariffs.append(Tariff(num, (row.get("rate") or "").strip(), duty))
        if len(goods) != 1:
            checks.append(Check("goods_number_count", "error",
                                f"line {ln_no} has {len(goods)} goods HTS numbers; expected exactly one", None))
            bad = True
        if value is None:
            checks.append(Check("no_entered_value", "error", f"line {ln_no} shows no entered value", None))
            bad = True
        if bad:
            continue
        for t in tariffs:
            try:
                expected = duty_on(value, ad_valorem(t.rate))
            except NotAdValorem:
                checks.append(Check("not_ad_valorem", "warning",
                                    f"line {ln_no}: {t.number} rate {t.rate!r} is not checked here", None))
                continue
            if expected != t.duty:
                checks.append(Check("line_duty_mismatch", "error",
                                    f"line {ln_no}: {t.rate} of {value} is {expected}, the form shows {t.duty}",
                                    None))
        lines.append(SummaryLine(ln_no, description, goods[0], value, tuple(tariffs)))

    total_value = usd("total_entered_value", ex.get("total_entered_value"), required=False)
    duty = usd("total_duty", ex.get("total_duty"))
    mpf = usd("mpf", ex.get("mpf"))
    hmf = usd("hmf", ex.get("hmf"), required=False) or Money.zero(USD)
    other = usd("total_other", ex.get("total_other"), required=False)
    total = usd("total", ex.get("total"))

    line_value = sum((ln.entered_value for ln in lines), Money.zero(USD))
    line_duty = sum((ln.duty for ln in lines), Money.zero(USD))
    if total_value is not None and lines and total_value != line_value:
        checks.append(Check("value_total_mismatch", "error",
                            f"lines add up to {line_value}, the form's total entered value is {total_value}",
                            "total_entered_value"))
    if duty is not None and lines and duty != line_duty:
        checks.append(Check("duty_total_mismatch", "error",
                            f"line duties add up to {line_duty}, block 37 shows {duty}", "total_duty"))
    if mpf is not None and other is not None and other != mpf + hmf:
        checks.append(Check("other_total_mismatch", "error",
                            f"MPF {mpf} and HMF {hmf} add up to {mpf + hmf}, block 39 shows {other}", "total_other"))
    if None not in (duty, mpf, total) and total != duty + mpf + hmf:
        checks.append(Check("total_mismatch", "error",
                            f"duty, MPF and HMF add up to {duty + mpf + hmf}, block 40 shows {total}", "total"))
    if hmf.minor and lines and percent_of(line_value, HMF_PERCENT) != hmf:
        checks.append(Check("hmf_mismatch", "warning", f"HMF {hmf} is not 0.125% of {line_value}", "hmf"))

    for path in ex.review_paths:
        f = ex.field(path)
        checks.append(Check("low_confidence", "error" if f and f.critical else "warning",
                            f"{path} read with confidence {f.confidence if f else None}", path))

    if number is None or entry_day is None or duty is None or mpf is None or total is None or not lines:
        return Parsed(None, checks)
    return Parsed(EntrySummary(
        entry_number=number, entry_type=entry_type or "01", summary_date=summary_day, entry_date=entry_day,
        port_code=(ex.get("port_code") or "").strip(), bl_number=(ex.get("bl_number") or "").strip().upper(),
        reference=(ex.get("reference_number") or "").strip(), country_of_origin=(ex.get("country_of_origin") or "").strip().upper(),
        export_date=export_day, lines=tuple(lines), entered_value=line_value, duty=duty, mpf=mpf, hmf=hmf,
        total=total), checks)
