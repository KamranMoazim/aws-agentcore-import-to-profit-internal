"""The importer's month-end close: what has to be true before the month's numbers are reported,
checked against the books (the ledger) and the operational records behind them.

Each item names the earlier day's code it runs, the question an auditor asks, the file it writes in
the evidence pack, and the test that proves it. Statuses:

  ok    nothing to do
  fix   an entry or a correction is needed before the month is closed
  note  true and to be disclosed, no entry (an approved payment the bank has not released yet)

Items, in the order a controller works through them:

  1 goods_in_transit     title passes at the Incoterm's point (day 1); 1300 must hold what is ours
                         and not yet received, and nothing else (day 17's postings)
  2 accruals             freight and duty accrued vs billed (days 8, 9); free time the terminal's
                         dates say is owed but nobody has billed yet must be accrued
  3 fx_revaluation       open CNY payables revalued at the month-end ECB rate (day 18)
  4 inventory            the warehouse count against the book (day 15), and the book's value against
                         the ledger's 1310
  5 true_ups_and_margin  a freight variance split between units sold and on hand (day 19), and no
                         order's margin called final while its shipment still has costs to come
  6 debit_notes          approved, unapplied debit notes are the 1320 receivable (day 13)
  7 payments             released means paid and in the books; approved means still owed (day 26)
  8 decision_log         the hash chain of every agent proposal and person's decision (day 22)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from truemargin import fx, incoterms, ledger, margin
from truemargin.freight.bill import FreeTimeRecord
from truemargin.inventory import reconcile
from truemargin.inventory.stock import StockLevel
from truemargin.ledger import FUNCTIONAL, Entry, Side
from truemargin.money import Money

OK, FIX, NOTE, NOT_CHECKED = "ok", "fix", "note", "not checked"
STALE_ACCRUAL_DAYS = 60          # an accrual with no bill after two months: chase it or release it

CHECKLIST: tuple[dict, ...] = (
    {"key": "goods_in_transit", "title": "Goods in transit at the Incoterm cut-off",
     "uses": "truemargin.incoterms.on_books_at (day 1), 1300 postings (day 17)",
     "auditor_asks": "Show me the goods you owned at month end that were not in your warehouse, and the B/L dates.",
     "file": "close/01-goods-in-transit.json", "test": "test_goods_on_the_water_at_month_end_are_ours_and_in_1300"},
    {"key": "accruals", "title": "Freight and duty accrued vs billed, free time owed",
     "uses": "truemargin.freight.bill.FreeTimeRecord (days 6, 9), 2100/2110 (days 8, 9, 17)",
     "auditor_asks": "Which costs of the month were not billed by close, how did you estimate them, and what came in after?",
     "file": "close/02-accruals.json", "test": "test_free_time_the_terminal_recorded_but_nobody_billed_is_accrued"},
    {"key": "fx_revaluation", "title": "Open CNY payables revalued at the month-end rate",
     "uses": "truemargin.fx.revaluation (day 18)",
     "auditor_asks": "Which foreign-currency balances were open, at what rate did you revalue them, and where is the rate from?",
     "file": "close/03-fx-revaluation.json", "test": "test_the_open_yuan_payable_is_revalued_at_the_november_rate"},
    {"key": "inventory", "title": "Warehouse count against the book, book against the ledger",
     "uses": "truemargin.inventory.reconcile.compare (day 15)",
     "auditor_asks": "Does the stock listing tie to the general ledger, and how were count differences resolved?",
     "file": "close/04-inventory.json", "test": "test_the_stock_book_ties_to_1310_and_the_count_matches"},
    {"key": "true_ups_and_margin", "title": "Landed cost true-ups and the margin report",
     "uses": "truemargin.margin.true_up and true_up_entry (day 19)",
     "auditor_asks": "When a cost arrived late, how much went to goods already sold, and which margins are still estimates?",
     "file": "close/05-true-ups-and-margin.json", "test": "test_no_order_is_final_while_its_shipment_still_has_costs_to_come"},
    {"key": "debit_notes", "title": "Open debit notes and the claims receivable",
     "uses": "truemargin.matching.debit_note statuses (day 13), 1320",
     "auditor_asks": "What do suppliers owe you, has each supplier accepted it, and how will it be settled?",
     "file": "close/06-debit-notes.json", "test": "test_approved_debit_notes_are_the_1320_receivable"},
    {"key": "payments", "title": "Payment runs: approved, released, in the books",
     "uses": "ops.payment_run and payment_request (day 26), ledger cash entries (day 17)",
     "auditor_asks": "Show me who approved and who released each payment, and that every payment out of the bank is in the books.",
     "file": "close/07-payments.json", "test": "test_a_released_payment_with_no_ledger_entry_stops_the_close"},
    {"key": "decision_log", "title": "The decision log's hash chain",
     "uses": "truemargin.evidence.chain.verify on ops.decision_record (days 22-24)",
     "auditor_asks": "How do I know the record of who decided what was not changed after the fact?",
     "file": "chain/chain-check.json", "test": "test_the_chain_check_finds_a_changed_a_deleted_and_a_reordered_record"},
)
BY_KEY = {c["key"]: c for c in CHECKLIST}


# ---- what the close reads ----------------------------------------------------------------------

@dataclass(frozen=True)
class ShipmentStatus:
    """What logistics knows about one shipment at month end."""
    ref: str
    incoterm: str
    cargo_ready: date | None = None
    on_board: date | None = None
    arrived: date | None = None
    received: date | None = None


@dataclass(frozen=True)
class FreeTime:
    shipment_ref: str
    record: FreeTimeRecord           # the terminal's dates (day 6 close-out, day 9)
    billed_on: date | None = None    # when a bill for it was posted, if one was


@dataclass(frozen=True)
class DebitNote:
    number: str
    supplier_code: str
    shipment_ref: str | None
    status: str                      # day 13: draft | pending_decision | approved | rejected | applied
    amount: Money


@dataclass(frozen=True)
class Payment:
    """One payment request of a day 26 run, with the ledger key its release posts under."""
    run_ref: str
    source_ref: str
    payee: str
    amount: Money
    status: str
    approved_on: date | None
    released_on: date | None
    ledger_key: str | None           # the entry key the release should have posted; None: no rule


@dataclass(frozen=True)
class Variance:
    """A cost that landed on inventory after the goods were received (day 19)."""
    bill_ref: str
    shipment_ref: str
    billed_on: date
    amount: Money
    basis: str
    layers: tuple[margin.Layer, ...]
    sold: tuple[margin.SoldLine, ...]


@dataclass(frozen=True)
class MarginRow:
    order_id: str
    shipment_ref: str
    kind: str                        # estimated | final (day 19)
    contribution: Money


@dataclass
class CloseInputs:
    month_end: date
    entries: list[Entry]
    shipments: list[ShipmentStatus] = field(default_factory=list)
    free_time: list[FreeTime] = field(default_factory=list)
    cny_per_usd: object = None       # Decimal, the ECB rate in force at month end
    cny_rate_date: date | None = None
    stock: list[StockLevel] = field(default_factory=list)
    books: dict[str, reconcile.Book] = field(default_factory=dict)
    known_skus: set[str] = field(default_factory=set)
    variances: list[Variance] = field(default_factory=list)
    margins: list[MarginRow] = field(default_factory=list)
    debit_notes: list[DebitNote] = field(default_factory=list)
    payments: list[Payment] = field(default_factory=list)
    chain: dict | None = None        # chain.Report.as_dict(), when the log was checked
    not_checked: tuple[str, ...] = ()  # items whose inputs the caller could not give: never reported ok


@dataclass
class Item:
    key: str
    status: str
    summary: str
    findings: list[str] = field(default_factory=list)
    figures: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        meta = BY_KEY[self.key]
        return {"key": self.key, "title": meta["title"], "status": self.status, "summary": self.summary,
                "findings": self.findings, "figures": self.figures, "uses": meta["uses"],
                "auditorAsks": meta["auditor_asks"], "file": meta["file"], "test": meta["test"]}


@dataclass
class CloseReport:
    month_end: date
    items: list[Item]

    @property
    def ready(self) -> bool:
        return all(i.status not in (FIX, NOT_CHECKED) for i in self.items)

    def item(self, key: str) -> Item:
        return next(i for i in self.items if i.key == key)

    def as_dict(self) -> dict:
        return {"monthEnd": self.month_end.isoformat(), "readyToClose": self.ready,
                "items": [i.as_dict() for i in self.items]}


# ---- the ledger at month end -------------------------------------------------------------------

def _dollars(minor: int) -> str:
    return f"${Money(minor, FUNCTIONAL).as_decimal():,.2f}"


def as_of(entries: list[Entry], on: date) -> list[Entry]:
    return [e for e in entries if e.entry_date <= on]


def balance(entries: list[Entry], account: str, **dims) -> int:
    """USD minor units on the account's normal side, over the lines that match every dim given."""
    normal = ledger.ACCOUNTS[account].normal_side
    total = 0
    for e in entries:
        for ln in e.lines:
            if ln.account != account or any(getattr(ln, k) != v for k, v in dims.items()):
                continue
            total += ln.usd.minor if ln.side is normal else -ln.usd.minor
    return total


def foreign_balance(entries: list[Entry], account: str, **dims) -> int:
    normal = ledger.ACCOUNTS[account].normal_side
    total = 0
    for e in entries:
        for ln in e.lines:
            if ln.account == account and all(getattr(ln, k) == v for k, v in dims.items()):
                total += ln.amount.minor if ln.side is normal else -ln.amount.minor
    return total


# ---- 1. goods in transit -----------------------------------------------------------------------

def title_date(s: ShipmentStatus) -> date | None:
    """The day the goods became the importer's, by the Incoterm (title passing with risk)."""
    ev = incoterms.on_books_at(s.incoterm)
    E = incoterms.Event
    return {E.AVAILABLE_AT_SELLER: s.cargo_ready, E.HANDED_TO_CARRIER: s.on_board, E.ALONGSIDE_SHIP: s.on_board,
            E.LOADED_ON_BOARD: s.on_board, E.AT_DESTINATION: s.arrived, E.UNLOADED_AT_DESTINATION: s.arrived,
            E.RECEIVED_AT_WAREHOUSE: s.received}.get(ev)


def goods_in_transit(c: CloseInputs) -> Item:
    books = as_of(c.entries, c.month_end)
    findings, rows = [], []
    for s in c.shipments:
        titled = title_date(s)
        ours = titled is not None and titled <= c.month_end
        received = s.received is not None and s.received <= c.month_end
        git = balance(books, "1300", shipment_ref=s.ref)
        state = "received" if received else ("in transit, ours" if ours else "not ours yet")
        rows.append({"shipment": s.ref, "incoterm": s.incoterm, "titlePassed": titled.isoformat() if titled else None,
                     "received": s.received.isoformat() if s.received else None, "state": state,
                     "goodsInTransit": _dollars(git)})
        if ours and not received and git <= 0:
            findings.append(f"{s.ref}: title passed on {titled} ({s.incoterm}) but 1300 holds nothing; book it")
        elif not ours and git != 0:
            findings.append(f"{s.ref}: {_dollars(git)} in 1300 before title passed; reverse it to next month")
        elif received and git != 0:
            findings.append(f"{s.ref}: received {s.received} but {_dollars(git)} is still in 1300")
    total = balance(books, "1300")
    in_transit = [r["shipment"] for r in rows if r["state"] == "in transit, ours"]
    summary = (f"{_dollars(total)} in transit: {', '.join(in_transit)}; the warehouse holds none of it"
               if in_transit else f"nothing ours on the water; 1300 is {_dollars(total)}")
    return Item("goods_in_transit", FIX if findings else OK, summary, findings,
                {"shipments": rows, "account1300": _dollars(total)})


# ---- 2. accruals -------------------------------------------------------------------------------

def _first_accrual(entries: list[Entry], account: str, shipment_ref: str) -> date | None:
    side = ledger.ACCOUNTS[account].normal_side
    days = [e.entry_date for e in entries for ln in e.lines
            if ln.account == account and ln.shipment_ref == shipment_ref and ln.side is side]
    return min(days) if days else None


def accruals(c: CloseInputs) -> Item:
    books = as_of(c.entries, c.month_end)
    findings, rows, notes = [], [], []
    refs = sorted({s.ref for s in c.shipments} | {f.shipment_ref for f in c.free_time})
    for ref in refs:
        freight, duty = balance(books, "2100", shipment_ref=ref), balance(books, "2110", shipment_ref=ref)
        owed = 0
        for ft in (f for f in c.free_time if f.shipment_ref == ref):
            r = ft.record
            stopped = [d for d in (r.stopped("demurrage"), r.stopped("detention")) if d]
            if not stopped or max(stopped) > c.month_end:
                continue                                   # still running: accrue it next month
            if ft.billed_on is None or ft.billed_on > c.month_end:
                owed += r.demurrage.minor + r.detention.minor
                late = f", billed {ft.billed_on}" if ft.billed_on else ", no bill yet"
                if freight < owed:
                    findings.append(
                        f"{ref}: accrue {_dollars(owed - freight)} free time on {r.container}: "
                        f"{r.demurrage_days} days demurrage {_dollars(r.demurrage.minor)} and {r.detention_days} days "
                        f"detention {_dollars(r.detention.minor)} by the terminal's dates, box back {max(stopped)}{late}")
        since = _first_accrual(books, "2100", ref)
        if freight > owed and since and (c.month_end - since).days > STALE_ACCRUAL_DAYS:
            notes.append(f"{ref}: {_dollars(freight)} freight accrued since {since} and still not billed; chase it")
        rows.append({"shipment": ref, "accruedFreight2100": _dollars(freight), "accruedDuty2110": _dollars(duty),
                     "freeTimeOwedNotBilled": _dollars(owed), "freeTimeOwedMinor": owed})
    status = FIX if findings else (NOTE if notes else OK)
    total = balance(books, "2100") + balance(books, "2110")
    return Item("accruals", status, f"{_dollars(total)} accrued at month end" +
                (f"; {len(findings)} cost(s) owed and not accrued" if findings else ""),
                findings + notes, {"shipments": rows})


# ---- 3. FX revaluation -------------------------------------------------------------------------

def open_cny_items(entries: list[Entry], on: date, account: str = "2010") -> list[fx.OpenItem]:
    """What is still owed in yuan per PO, at what the books carry it, before this month's revaluation."""
    key = fx.revaluation_key(account, on)
    books = [e for e in as_of(entries, on) if e.key != key]
    pos = sorted({ln.po_number for e in books for ln in e.lines if ln.account == account}, key=str)
    out = []
    for po in pos:
        lines = [ln for e in books for ln in e.lines if ln.account == account and ln.po_number == po]
        sup = next((ln.supplier_code for ln in lines if ln.supplier_code), None)
        out.append(fx.OpenItem(account, po, sup, Money(foreign_balance(books, account, po_number=po), "CNY"),
                               Money(balance(books, account, po_number=po), FUNCTIONAL)))
    return out


def fx_revaluation(c: CloseInputs) -> Item:
    items = open_cny_items(c.entries, c.month_end)
    findings, rows = [], []
    for it in items:
        rows.append({"po": it.po_number, "supplier": it.supplier_code, "cnyOwed": str(it.foreign.as_decimal()),
                     "carriedAt": _dollars(it.carrying.minor)})
        if it.foreign.minor == 0 and it.carrying.minor != 0:
            findings.append(f"{it.po_number}: no yuan owed but {_dollars(it.carrying.minor)} left on 2010; clear it")
    owed = [i for i in items if i.foreign.minor > 0]
    if not owed:
        return Item("fx_revaluation", FIX if findings else OK, "no yuan owed at month end", findings,
                    {"openItems": rows})
    expected = fx.revaluation(c.month_end, owed, c.cny_per_usd, c.cny_rate_date)
    key = fx.revaluation_key("2010", c.month_end)
    posted = next((e for e in c.entries if e.key == key), None)
    lines = [] if expected is None else [{"account": ln.account, "side": ln.side.value, "usd": str(ln.usd.as_decimal()),
                                          "memo": ln.memo} for ln in expected.lines]
    if expected is not None and posted is None:
        findings.append(f"post {key}: {expected.description}")
    elif expected is not None and posted is not None and \
            [(ln.account, ln.side, ln.usd) for ln in posted.lines] != [(ln.account, ln.side, ln.usd) for ln in expected.lines]:
        findings.append(f"{key} was posted with other amounts than the {c.cny_per_usd} rate gives; repost it")
    cny = sum(i.foreign.minor for i in owed)
    return Item("fx_revaluation", FIX if findings else OK,
                f"CNY {Money(cny, 'CNY').as_decimal():,} owed, revalued at {c.cny_per_usd} per USD "
                f"(ECB {c.cny_rate_date})", findings,
                {"openItems": rows, "rate": str(c.cny_per_usd), "rateDate": c.cny_rate_date.isoformat(),
                 "entry": lines, "posted": posted is not None})


# ---- 4. inventory ------------------------------------------------------------------------------

def inventory(c: CloseInputs) -> Item:
    lines = reconcile.compare(c.stock, c.books, c.known_skus)
    findings = []
    rows = []
    for ln in lines:
        rows.append({"sku": ln.sku, "counted": ln.counted, "quarantine": ln.quarantine, "book": ln.book,
                     "difference": ln.difference, "atCost": _dollars(ln.value_minor)})
        if not ln.known:
            findings.append(f"{ln.sku}: {ln.counted} on the warehouse's shelf, unknown to the books")
        elif ln.difference:
            findings.append(f"{ln.sku}: counted {ln.counted}, book {ln.book}: {ln.difference:+d} units, "
                            f"{_dollars(ln.value_minor)} at cost; count again or adjust")
    sub = sum(b.value_minor for b in c.books.values())
    gl = balance(as_of(c.entries, c.month_end), "1310")
    if sub != gl:
        findings.append(f"the stock book is {_dollars(sub)}, 1310 is {_dollars(gl)}: {_dollars(gl - sub)} to explain")
    quarantine = sum(ln.quarantine for ln in lines)
    return Item("inventory", FIX if findings else OK,
                f"{len(lines)} SKUs, stock book {_dollars(sub)} against 1310 {_dollars(gl)}"
                + (f", {quarantine} units in damage bins counted apart" if quarantine else ""),
                findings, {"lines": rows, "stockBook": _dollars(sub), "ledger1310": _dollars(gl)})


# ---- 5. true-ups and the margin report ---------------------------------------------------------

def true_ups_and_margin(c: CloseInputs, open_costs: dict[str, int] | None = None) -> Item:
    """open_costs: shipment -> dollars still to come (from the accruals item)."""
    books = as_of(c.entries, c.month_end)
    findings, rows = [], []
    for v in c.variances:
        if v.billed_on > c.month_end:
            continue
        t = margin.true_up(v.amount, v.layers, v.sold, v.basis)
        posted = sum(ln.usd.minor for e in books if e.source == margin.SOURCE_TRUE_UP and e.source_ref == v.bill_ref
                     for ln in e.lines if ln.account == "5010" and ln.side is Side.DEBIT) - \
            sum(ln.usd.minor for e in books if e.source == margin.SOURCE_TRUE_UP and e.source_ref == v.bill_ref
                for ln in e.lines if ln.account == "5010" and ln.side is Side.CREDIT)
        rows.append({"bill": v.bill_ref, "shipment": v.shipment_ref, "variance": _dollars(v.amount.minor),
                     "toCogs": _dollars(t.to_cogs.minor), "toInventory": _dollars(t.to_inventory.minor),
                     "posted5010": _dollars(posted)})
        if posted != t.to_cogs.minor:
            findings.append(f"{v.bill_ref}: {_dollars(t.to_cogs.minor)} of the {_dollars(v.amount.minor)} belongs to "
                            f"units already sold, {_dollars(posted)} is on 5010; post the true-up")
    open_costs = open_costs or {}
    for ref in sorted({m.shipment_ref for m in c.margins}):
        early = [m.order_id for m in c.margins if m.shipment_ref == ref and m.kind == "final"]
        if early and open_costs.get(ref, 0) > 0:
            findings.append(f"{len(early)} order(s) of {ref} show a final margin ({', '.join(early)}), but {ref} "
                            f"still has {_dollars(open_costs[ref])} of costs to come; report them as estimated")
    kinds = {k: sum(1 for m in c.margins if m.kind == k) for k in ("estimated", "final")}
    return Item("true_ups_and_margin", FIX if findings else OK,
                f"{len(rows)} true-up(s); margins: {kinds['final']} final, {kinds['estimated']} estimated",
                findings, {"trueUps": rows, "margins": [{"order": m.order_id, "shipment": m.shipment_ref,
                                                         "kind": m.kind, "contribution": _dollars(m.contribution.minor)}
                                                        for m in c.margins]})


# ---- 6. debit notes ----------------------------------------------------------------------------

def debit_notes(c: CloseInputs) -> Item:
    receivable = [d for d in c.debit_notes if d.status == "approved"]
    waiting = [d for d in c.debit_notes if d.status in ("draft", "pending_decision")]
    owed = sum(d.amount.minor for d in receivable)
    gl = balance(as_of(c.entries, c.month_end), "1320")
    findings = []
    if gl != owed:
        findings.append(f"1320 is {_dollars(gl)} but approved, unapplied debit notes come to {_dollars(owed)}")
    notes = [f"{d.number} ({d.supplier_code}, {_dollars(d.amount.minor)}) is {d.status}: not a receivable until "
             "a person approves it" for d in waiting]
    return Item("debit_notes", FIX if findings else (NOTE if notes or receivable else OK),
                f"{len(receivable)} open debit note(s), {_dollars(owed)} receivable; 1320 is {_dollars(gl)}",
                findings + notes, {"notes": [{"number": d.number, "supplier": d.supplier_code, "status": d.status,
                                              "amount": _dollars(d.amount.minor), "shipment": d.shipment_ref}
                                             for d in c.debit_notes]})


# ---- 7. payments -------------------------------------------------------------------------------

def payments(c: CloseInputs) -> Item:
    keys = {e.key for e in as_of(c.entries, c.month_end)}
    findings, notes, rows = [], [], []
    for p in c.payments:
        released = p.released_on is not None and p.released_on <= c.month_end
        in_books = p.ledger_key is not None and p.ledger_key in keys
        rows.append({"run": p.run_ref, "source": p.source_ref, "payee": p.payee,
                     "amount": f"{p.amount.currency} {p.amount.as_decimal():,}", "status": p.status,
                     "approved": p.approved_on.isoformat() if p.approved_on else None,
                     "released": p.released_on.isoformat() if p.released_on else None, "inBooks": in_books})
        if released and not in_books:
            why = "no posting rule for it" if p.ledger_key is None else f"no entry {p.ledger_key}"
            findings.append(f"{p.source_ref}: released to {p.payee} on {p.released_on} but not in the books "
                            f"({why}); post the payment before closing")
        elif not released and p.approved_on and p.approved_on <= c.month_end:
            notes.append(f"{p.source_ref}: approved {p.approved_on}, not released by month end: still owed, "
                         "stays in accounts payable")
    return Item("payments", FIX if findings else (NOTE if notes else OK),
                f"{sum(1 for r in rows if r['released'] and r['released'] <= c.month_end.isoformat())} released, "
                f"{len(notes)} approved and waiting for the bank", findings + notes, {"requests": rows})


# ---- 8. the decision log -----------------------------------------------------------------------

def decision_log(c: CloseInputs) -> Item:
    if c.chain is None:
        return Item("decision_log", FIX, "the decision log was not checked", ["run the chain check"])
    f = [f"record {x['recordId']}: {x['kind']}: {x['message']}" for x in c.chain["findings"]]
    head = c.chain.get("head") or {}
    return Item("decision_log", FIX if f else OK,
                f"{c.chain['records']} records, chain {'intact' if not f else 'BROKEN'}"
                + (f", head {head.get('hash', '')[:12]}" if head else ""), f, {"chain": c.chain})


def run(c: CloseInputs) -> CloseReport:
    acc = accruals(c)
    open_costs = {r["shipment"]: r["freeTimeOwedMinor"] for r in acc.figures["shipments"] if r["freeTimeOwedMinor"]}
    items = [goods_in_transit(c), acc, fx_revaluation(c), inventory(c), true_ups_and_margin(c, open_costs),
             debit_notes(c), payments(c), decision_log(c)]
    for it in items:
        if it.key in c.not_checked:
            it.status = NOT_CHECKED
            it.findings.insert(0, "the system could not read this item's inputs; check it by hand and keep the "
                                  "working paper with the pack")
    return CloseReport(c.month_end, items)
