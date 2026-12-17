"""Day 12 on a real Postgres: PO x receipt x invoice for the running example, re-runs, versions, exceptions."""
import json
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from db import matching_repo, receiving_repo
from db.executor import DatabaseError
from db.purchasing_repo import NotFound
from integrations.cin7.receipts import parse_advanced_purchase
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import save
from tests.db.test_receiving import TASK_1, asn_ready, run_poll  # noqa: F401  (fixture)
from truemargin.receiving.receipt import Count, Receipt

pytest.importorskip("psycopg")

CLERK = "arn:aws:iam::111122223333:user/ap-clerk"


@pytest.fixture()
def billed(asn_ready):
    """Day 2's two invoices, day 3's packing lists and booking: everything but the receipts."""
    docs = {name: save(asn_ready, name)[0] for name in ("ci_fsly_260918", "ci_dgbw_bw261107")}
    asn_ready.docs = docs
    return asn_ready


@pytest.fixture()
def pass1(billed):
    run_poll(billed, "poll_2026-11-24.json")
    return billed


@pytest.fixture()
def pass2(pass1):
    run_poll(pass1, "poll_2026-11-25.json")
    return pass1


def match(db, po, **kw):
    return matching_repo.run(db, po, trigger=kw.pop("trigger", "api"), triggered_by=kw.pop("by", CLERK), **kw)


def lines(out):
    return {ln["sku"]: ln for ln in out["lines"]}


def exceptions(db):
    rows = db.execute("""SELECT id, exception_key, type, stage, status, owner_role, title, supplier_code, po_number,
                                shipment_ref, document_id, amount_minor, currency, raised_by, evidence
                         FROM ops.exception WHERE stage = 'matching' ORDER BY id""")
    for r in rows:
        r["evidence"] = r["evidence"] if isinstance(r["evidence"], dict) else json.loads(r["evidence"])
    return rows


def counts(db):
    return db.execute("""SELECT (SELECT count(*) FROM matching.match_run) AS runs,
                                (SELECT count(*) FROM matching.match_result) AS results,
                                (SELECT count(*) FROM matching.variance) AS variances,
                                (SELECT count(*) FROM ops.exception) AS exceptions""")[0]


def pass1_receipt() -> Receipt:
    body = load_json("cin7/poll_2026-11-24.json")["exchanges"][1]["response"]["body"]
    return parse_advanced_purchase(body).receipts[0]


# ---- schema -----------------------------------------------------------------------------------------

def test_migration_adds_the_matching_schema(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'matching'")}
    assert {"matching.line_policy", "matching.match_run", "matching.match_result", "matching.variance",
            "matching.current_variance"} <= tables          # day 13 adds the debit note tables beside them


def test_a_variance_outside_tolerance_cannot_be_stored_without_an_exception(pass1):
    match(pass1, "PO-1042")
    with pytest.raises(DatabaseError) as e:
        pass1.execute("UPDATE matching.variance SET exception_id = NULL WHERE kind = 'quantity_short'")
    assert e.value.kind == "check"
    with pytest.raises(DatabaseError):
        pass1.execute("""UPDATE matching.variance SET within_tolerance = true WHERE kind = 'quantity_short'""")


def test_only_one_current_result_per_po_line(pass1):
    match(pass1, "PO-1042")
    with pytest.raises(DatabaseError) as e:
        pass1.execute("""
            INSERT INTO matching.match_result (run_id, po_number, line_no, item_code, sku, supplier_code, mode, status,
                currency, ordered, invoiced, invoiced_minor, payable_quantity, payable_minor, disputed_minor,
                inputs_hash, inputs)
            SELECT run_id, po_number, line_no, item_code, sku, supplier_code, mode, status, currency, ordered,
                   invoiced, invoiced_minor, payable_quantity, payable_minor, disputed_minor, inputs_hash, inputs
            FROM matching.match_result WHERE line_no = 2""")
    assert e.value.kind == "unique"


# ---- the running example ------------------------------------------------------------------------------

def test_pass_1_oak_tables_match_and_the_lamps_are_short_outside_tolerance(pass1):
    out = match(pass1, "PO-1042")
    assert (out["outcome"], out["linesChanged"]) == ("new", 2)
    assert out["exceptionsRaised"] == ["match:PO-1042:2:quantity_short"]
    got = lines(out)
    oak, lamp = got["OAK-SIDE-NAT"], got["LAMP-CER-SAGE"]
    assert (oak["status"], oak["ordered"], oak["received"], oak["damaged"], oak["invoiced"]) == (
        "matched", 240, 240, 3, 240)
    assert (oak["payableQuantity"], oak["payable"], oak["disputed"], oak["variances"]) == (
        240, "11,640.00 USD", "0.00 USD", [])
    assert "not a supplier variance" in oak["notes"][0]          # FOB: the 3 damaged are ours to claim
    assert (lamp["status"], lamp["received"], lamp["invoiced"], lamp["payableQuantity"]) == ("short", 95, 100, 95)
    assert (lamp["payable"], lamp["disputed"]) == ("2,090.00 USD", "110.00 USD")
    (v,) = lamp["variances"]
    assert (v["varianceKey"], v["kind"], v["quantity"], v["amount"], v["amountUsd"], v["percentBp"]) == (
        "PO-1042:2:quantity_short", "quantity_short", 5, "110.00 USD", "110.00 USD", 500)
    assert (v["withinTolerance"], v["exceptionKey"], v["exceptionStatus"], v["occurredOn"]) == (
        False, "match:PO-1042:2:quantity_short", "open", "2026-11-24")
    assert "not under 2.00%" in v["reason"]


def test_the_lamp_exception_is_the_clerks_with_its_evidence(pass1):
    match(pass1, "PO-1042")
    (e,) = exceptions(pass1)
    ev = e.pop("evidence")
    e.pop("id")
    assert e == {"exception_key": "match:PO-1042:2:quantity_short", "type": "match.quantity_short",
                 "stage": "matching", "status": "open", "owner_role": "ap_clerk",
                 "title": "5 LAMP-CER-SAGE billed but not received, PO-1042 (110.00 USD, 5.00%)",
                 "supplier_code": "FSLY", "po_number": "PO-1042", "shipment_ref": "SHP-1042",
                 "document_id": pass1.docs["ci_fsly_260918"], "amount_minor": 11000, "currency": "USD",
                 "raised_by": "match-engine"}
    assert ev["varianceKey"] == "PO-1042:2:quantity_short"
    assert ev["inputs"]["received"]["receipts"] == [[TASK_1, 1]]
    assert [i["invoiceNumber"] for i in ev["inputs"]["invoices"]] == ["LY-CI-260918"]
    assert ev["tolerances"]["quantity"] == {"max_bp": 200, "max_usd_minor": 20000, "max_recent": 3, "window_days": 90}
    assert ev["rates"]["source"].startswith("stub until day 18")


def test_day_13_finds_the_lamp_variance_by_its_stable_key(pass1):
    match(pass1, "PO-1042")
    v = matching_repo.variance(pass1, "PO-1042:2:quantity_short")
    assert (v["quantity"], v["amount_minor"], v["currency"], v["sku"], v["item_code"], v["exception_key"]) == (
        5, 11000, "USD", "LAMP-CER-SAGE", "LY-LP-2210", "match:PO-1042:2:quantity_short")
    assert matching_repo.variance(pass1, "PO-1042:1:quantity_short") is None


def test_after_pass_1_the_throws_are_awaiting_receipt_not_short(pass1):
    out = match(pass1, "PO-1043")
    assert {s: (ln["status"], ln["received"], ln["invoiced"], ln["payable"]) for s, ln in lines(out).items()} == {
        "THROW-LIN-130": ("awaiting_receipt", None, 400, "0.00 CNY"),
        "THROW-LIN-150": ("awaiting_receipt", None, 200, "0.00 CNY")}
    assert out["exceptionsRaised"] == []


def test_pass_2_throws_match_and_the_3_over_are_accepted_into_stock(pass2):
    match(pass2, "PO-1043")                      # after pass 1, as the poll would have
    out = match(pass2, "PO-1043")
    t130, t150 = lines(out)["THROW-LIN-130"], lines(out)["THROW-LIN-150"]
    assert (t130["status"], t130["received"], t130["payable"], t130["variances"]) == (
        "matched", 400, "27,200.00 CNY", [])
    assert (t150["status"], t150["received"], t150["invoiced"], t150["payableQuantity"]) == ("matched", 203, 200, 200)
    assert (t150["payable"], t150["disputed"], t150["acceptedUnbilled"]) == ("17,100.00 CNY", "0.00 CNY", 3)
    (v,) = t150["variances"]
    assert (v["kind"], v["quantity"], v["amount"], v["amountUsd"], v["percentBp"], v["withinTolerance"]) == (
        "quantity_over", 3, "256.50 CNY", "36.00 USD", 150, True)
    assert v["exceptionKey"] is None and "accepted without a person" in v["reason"]
    assert exceptions(pass2) == []


def test_totals_per_currency_and_the_po_is_not_matched_while_a_line_is_short(pass2):
    match(pass2, "PO-1042")
    match(pass2, "PO-1043")
    po42 = matching_repo.current(pass2, "PO-1042")
    assert po42["matched"] is False
    assert po42["totals"] == [{"currency": "USD", "invoiced": "13,840.00 USD", "payable": "13,730.00 USD",
                               "disputed": "110.00 USD"}]
    po43 = matching_repo.current(pass2, "PO-1043")
    assert po43["matched"] is True
    assert po43["totals"] == [{"currency": "CNY", "invoiced": "44,300.00 CNY", "payable": "44,300.00 CNY",
                               "disputed": "0.00 CNY"}]
    assert po43["lastRun"]["triggered_by"] == CLERK


# ---- idempotency and versions ----------------------------------------------------------------------------

def test_running_the_match_again_writes_nothing(pass2):
    first = match(pass2, "PO-1042")
    before = counts(pass2)
    again = match(pass2, "PO-1042", trigger="receipt", by="event:abc")
    assert again["outcome"] == "unchanged" and again["runId"] == first["runId"]
    assert again["exceptionsRaised"] == [] and counts(pass2) == before
    assert again["lines"] == first["lines"]


def test_a_repost_of_the_same_receipt_changes_nothing(pass2):
    match(pass2, "PO-1042")
    before = counts(pass2)
    receiving_repo.save_receipt(pass2, pass1_receipt())           # a sighting, times_seen + 1
    assert match(pass2, "PO-1042")["outcome"] == "unchanged" and counts(pass2) == before


def test_a_recount_supersedes_the_result_and_clears_the_exception_then_reopens_it(pass1):
    match(pass1, "PO-1042")
    (exc,) = exceptions(pass1)
    first = pass1_receipt()
    # The warehouse finds the 5 lamps in another bin and corrects the receiving task.
    found = replace(first, counts=first.counts + (Count("LAMP-CER-SAGE", 5, "A-05", "", "LY-LP-2210"),))
    assert receiving_repo.save_receipt(pass1, found).version == 2
    out = match(pass1, "PO-1042")
    # Both lines now rest on receipt version 2, so both get a new result; only the lamps changed status.
    assert (out["outcome"], out["linesChanged"]) == ("changed", 2)
    assert out["exceptionsCleared"] == ["match:PO-1042:2:quantity_short"]
    lamp = lines(out)["LAMP-CER-SAGE"]
    assert (lamp["status"], lamp["received"], lamp["payable"], lamp["variances"]) == (
        "matched", 100, "2,200.00 USD", [])
    rows = pass1.execute("""SELECT is_current, superseded_by IS NOT NULL AS superseded, status
                            FROM matching.match_result WHERE line_no = 2 ORDER BY id""")
    assert rows == [{"is_current": False, "superseded": True, "status": "short"},
                    {"is_current": True, "superseded": False, "status": "matched"}]
    (cleared,) = exceptions(pass1)
    assert cleared["status"] == "resolved" and "clearedByMatch" in cleared["evidence"]
    # ... and it was the wrong bin after all: version 3, back to 95. The same exception opens again.
    assert receiving_repo.save_receipt(pass1, first).version == 3
    again = match(pass1, "PO-1042")
    assert again["exceptionsRaised"] == []
    (reopened,) = exceptions(pass1)
    assert (reopened["id"], reopened["status"]) == (exc["id"], "open")
    assert "clearedByMatch" not in reopened["evidence"]
    assert reopened["evidence"]["inputs"]["received"]["receipts"] == [[TASK_1, 3]]


def test_an_exception_a_person_closed_is_not_reopened_or_rewritten(pass1):
    match(pass1, "PO-1042")
    pass1.execute("UPDATE ops.exception SET status = 'resolved', title = 'debit note DN-1042-01 agreed', "
                  "resolved_at = now(), resolution = 'debit_note'")   # day 21: closed means a resolution
    first = pass1_receipt()
    receiving_repo.save_receipt(pass1, replace(first, counts=first.counts + (
        Count("LAMP-CER-SAGE", 1, "A-05", "", "LY-LP-2210"),)))       # 96 now: still short
    out = match(pass1, "PO-1042")
    assert out["exceptionsRaised"] == [] and out["exceptionsCleared"] == []
    (e,) = exceptions(pass1)
    assert (e["status"], e["title"]) == ("resolved", "debit note DN-1042-01 agreed")
    (v,) = lines(out)["LAMP-CER-SAGE"]["variances"]
    assert (v["quantity"], v["exceptionKey"], v["exceptionStatus"]) == (4, "match:PO-1042:2:quantity_short",
                                                                       "resolved")


# ---- partial receipts -------------------------------------------------------------------------------------

def receipt(task, on, lamps, oak=0):
    counts = [Count("LAMP-CER-SAGE", lamps, "A-04", "", "LY-LP-2210")]
    if oak:
        counts.append(Count("OAK-SIDE-NAT", oak, "A-01", "", "LY-ST-0458"))
    return Receipt("cin7", task, "7c1e4b52-1042", "PO-1042", "Harborview 3PL - Newark", on, tuple(counts))


def test_a_partial_receipt_is_not_a_short_until_receiving_closes(billed):
    receiving_repo.save_receipt(billed, receipt("task-a", date(2026, 11, 24), 60, oak=240))
    lamp = lines(match(billed, "PO-1042"))["LAMP-CER-SAGE"]
    assert (lamp["status"], lamp["received"], lamp["payableQuantity"], lamp["payable"], lamp["disputed"]) == (
        "partial", 60, 60, "1,320.00 USD", "880.00 USD")
    assert lamp["variances"] == [] and exceptions(billed) == []
    # Second pass: 35 more, and the warehouse closes the purchase.
    receiving_repo.save_receipt(billed, receipt("task-b", date(2026, 11, 26), 35))
    receiving_repo.mark_po_received(billed, "PO-1042")
    lamp = lines(match(billed, "PO-1042"))["LAMP-CER-SAGE"]
    assert (lamp["status"], lamp["received"], lamp["disputed"]) == ("short", 95, "110.00 USD")
    (v,) = lamp["variances"]
    assert (v["quantity"], v["occurredOn"]) == (5, "2026-11-26")      # dated by the last receipt
    inputs = exceptions(billed)[0]["evidence"]["inputs"]["received"]
    assert inputs["receipts"] == [["task-a", 1], ["task-b", 1]] and inputs["received"] == 95


def test_a_partial_that_completes_matches_without_waiting_for_the_close(billed):
    receiving_repo.save_receipt(billed, receipt("task-a", date(2026, 11, 24), 60, oak=240))
    receiving_repo.save_receipt(billed, receipt("task-b", date(2026, 11, 26), 40))
    got = lines(match(billed, "PO-1042"))
    assert got["LAMP-CER-SAGE"]["status"] == "matched" and got["OAK-SIDE-NAT"]["status"] == "matched"


# ---- price variances (the running example's invoices agree with the POs on price) ----------------------

def invoice_with_lamp_price(db, price: str, amount: str, total: str):
    ci = load_json("bda/ci_fsly_260918.result.json")["inference_result"]
    items = [dict(ln) for ln in ci["line_items"]]
    items[1].update(unit_price=price, amount=amount)
    return save(db, "ci_fsly_260918", line_items=items, total_amount=total)[0]


def test_a_lamp_price_above_the_po_by_more_than_1_percent_goes_to_the_clerk(asn_ready):
    invoice_with_lamp_price(asn_ready, "22.40", "2,240.00", "13,880.00")
    run_poll(asn_ready, "poll_2026-11-24.json")
    out = match(asn_ready, "PO-1042")
    lamp = lines(out)["LAMP-CER-SAGE"]
    assert lamp["status"] == "short"                       # quantity first; the price is a second variance
    kinds = {v["kind"]: v for v in lamp["variances"]}
    price = kinds["price"]
    assert (price["amount"], price["percentBp"], price["direction"], price["withinTolerance"]) == (
        "40.00 USD", 182, "invoice_above_po", False)
    assert price["occurredOn"] == "2026-10-18"              # dated by the invoice
    # 95 received, paid at the PO price: 2,090.00. The rest of 2,240.00 is disputed.
    assert (lamp["payable"], lamp["disputed"]) == ("2,090.00 USD", "150.00 USD")
    assert sorted(out["exceptionsRaised"]) == ["match:PO-1042:2:price", "match:PO-1042:2:quantity_short"]
    titles = {e["type"]: e["title"] for e in exceptions(asn_ready)}
    assert titles["match.price"] == "LAMP-CER-SAGE invoiced above the PO price, PO-1042 (40.00 USD, 1.82%)"


def test_a_cent_of_rounding_on_the_price_is_accepted_and_paid_as_billed(asn_ready):
    invoice_with_lamp_price(asn_ready, "22.01", "2,201.00", "13,841.00")
    first = pass1_receipt()
    receiving_repo.save_receipt(asn_ready, replace(first, counts=first.counts + (
        Count("LAMP-CER-SAGE", 5, "A-05", "", "LY-LP-2210"),)))
    receiving_repo.mark_po_received(asn_ready, "PO-1042")
    lamp = lines(match(asn_ready, "PO-1042"))["LAMP-CER-SAGE"]
    (v,) = lamp["variances"]
    assert (lamp["status"], v["kind"], v["amount"], v["percentBp"], v["withinTolerance"]) == (
        "matched", "price", "1.00 USD", 5, True)
    assert (lamp["payable"], lamp["disputed"]) == ("2,201.00 USD", "0.00 USD")
    assert exceptions(asn_ready) == []


def test_a_line_billed_that_was_never_ordered(asn_ready):
    ci = load_json("bda/ci_fsly_260918.result.json")["inference_result"]
    items = [dict(ln) for ln in ci["line_items"]] + [{
        "item_code": "LY-PK-0001", "description": "Export carton reinforcement", "hs_code": "", "country_of_origin": "",
        "quantity": "1", "unit": "LOT", "unit_price": "85.00", "amount": "85.00"}]
    save(asn_ready, "ci_fsly_260918", line_items=items, total_amount="13,925.00")
    out = match(asn_ready, "PO-1042")
    extra = lines(out)["UNMAPPED:LY-PK-0001"]
    assert (extra["lineNo"], extra["status"], extra["payable"], extra["disputed"]) == (
        None, "not_on_po", "0.00 USD", "85.00 USD")
    assert "match:PO-1042:x-LY-PK-0001:not_on_po" in out["exceptionsRaised"]


# ---- the supplier's record over 90 days --------------------------------------------------------------------

def plant_earlier_variances(db, dates):
    """Three earlier receipts from Dongguan, each a little over, accepted at the time (other POs)."""
    run = db.execute("""INSERT INTO matching.match_run (po_number, inputs_hash, trigger, triggered_by, tolerances,
                                                        rates, lines_changed)
                        VALUES ('PO-0990', repeat('0', 64), 'manual', 'test', '{}', '{}', 0) RETURNING id""")[0]["id"]
    for n, on in enumerate(dates, 1):
        rid = db.execute("""
            INSERT INTO matching.match_result (run_id, po_number, line_no, item_code, sku, supplier_code, mode, status,
                currency, ordered, received, invoiced, invoiced_minor, payable_quantity, payable_minor,
                disputed_minor, accepted_unbilled, inputs_hash, inputs)
            VALUES (:run, :po, 1, 'BW-TH-13017', 'THROW-LIN-130', 'DGBW', 'three_way', 'matched', 'CNY', 300, 302,
                    300, 2040000, 300, 2040000, 0, 2, repeat('1', 64), '{}') RETURNING id""",
            {"run": run, "po": f"PO-099{n}"})[0]["id"]
        db.execute("""INSERT INTO matching.variance (result_id, variance_key, kind, supplier_code, quantity,
                          amount_minor, currency, amount_usd_minor, percent_bp, within_tolerance, rule, reason,
                          occurred_on)
                      VALUES (:r, :k, 'quantity_over', 'DGBW', 2, 13600, 'CNY', 1909, 67, true, 'quantity', 'test', :on)""",
                   {"r": rid, "k": f"PO-099{n}:1:quantity_over", "on": on})


def test_a_fourth_variance_in_90_days_goes_to_a_person_even_inside_2_percent(pass2):
    plant_earlier_variances(pass2, [date(2026, 9, 1), date(2026, 10, 2), date(2026, 11, 3)])
    out = match(pass2, "PO-1043")
    t150 = lines(out)["THROW-LIN-150"]
    (v,) = t150["variances"]
    assert (t150["status"], v["withinTolerance"], v["percentBp"]) == ("over", False, 150)
    assert "already has 3 quantity variances in 90 days" in v["reason"]
    assert out["exceptionsRaised"] == ["match:PO-1043:2:quantity_over"]
    # Over and outside tolerance: pay what was billed, and the 3 extra wait for a person's decision.
    assert (t150["payable"], t150["acceptedUnbilled"]) == ("17,100.00 CNY", 0)


def test_a_variance_older_than_90_days_does_not_count(pass2):
    # 2026-08-27 is 90 days before 2026-11-25: outside the window (as_of - 90, as_of].
    plant_earlier_variances(pass2, [date(2026, 8, 27), date(2026, 10, 2), date(2026, 11, 3)])
    (v,) = lines(match(pass2, "PO-1043"))["THROW-LIN-150"]["variances"]
    assert v["withinTolerance"] is True and "2 earlier in 90 days" in v["reason"]


def test_another_suppliers_variances_do_not_count(pass2):
    plant_earlier_variances(pass2, [date(2026, 9, 1), date(2026, 10, 2), date(2026, 11, 3)])
    pass2.execute("UPDATE matching.variance SET supplier_code = 'FSLY'")
    (v,) = lines(match(pass2, "PO-1043"))["THROW-LIN-150"]["variances"]
    assert v["withinTolerance"] is True


# ---- two-way ---------------------------------------------------------------------------------------------

def test_a_two_way_line_is_paid_against_po_and_invoice_without_a_receipt(billed):
    matching_repo.set_mode(billed, "PO-1043", 2, "two_way",
                           "shipped by the factory straight to the marketplace warehouse", CLERK)
    got = lines(match(billed, "PO-1043"))
    assert (got["THROW-LIN-150"]["mode"], got["THROW-LIN-150"]["status"], got["THROW-LIN-150"]["payable"]) == (
        "two_way", "matched", "17,100.00 CNY")
    assert (got["THROW-LIN-130"]["mode"], got["THROW-LIN-130"]["status"]) == ("three_way", "awaiting_receipt")


def test_two_way_is_a_persons_decision_with_a_reason(billed):
    with pytest.raises(DatabaseError):
        matching_repo.set_mode(billed, "PO-1043", 2, "two_way", "because", CLERK)
    with pytest.raises(DatabaseError):
        matching_repo.set_mode(billed, "PO-1043", 2, "two_way", "no receipt for these ones", "match-engine")


# ---- misc ------------------------------------------------------------------------------------------------

def test_a_po_we_never_issued(billed):
    with pytest.raises(NotFound):
        match(billed, "PO-0988")
    with pytest.raises(NotFound):
        matching_repo.current(billed, "PO-0988")


def test_a_po_with_no_invoice_and_no_receipt_waits(asn_ready):
    got = lines(match(asn_ready, "PO-1042"))
    assert {s: ln["status"] for s, ln in got.items()} == {"OAK-SIDE-NAT": "awaiting_receipt",
                                                          "LAMP-CER-SAGE": "awaiting_receipt"}


def test_received_but_not_billed_is_an_accrual_not_a_variance(asn_ready):
    run_poll(asn_ready, "poll_2026-11-24.json")
    got = lines(match(asn_ready, "PO-1042"))
    assert (got["LAMP-CER-SAGE"]["status"], got["LAMP-CER-SAGE"]["variances"]) == ("awaiting_invoice", [])
    assert "accrue it at the PO price (2,090.00 USD)" in got["LAMP-CER-SAGE"]["notes"][0]


# ---- the Lambdas -----------------------------------------------------------------------------------------

@pytest.fixture()
def handler(pass1, monkeypatch):
    import lambdas.match.handler as h
    from tests.support import aws_fakes
    monkeypatch.setattr(h, "_db", pass1)
    monkeypatch.setattr(h, "_sfn", aws_fakes.StepFunctions())       # day 13: drafting starts after a match
    monkeypatch.setattr(h, "_events", aws_fakes.Events())
    monkeypatch.setenv("DEBIT_NOTE_MACHINE_ARN", "arn:aws:states:us-east-1:111122223333:stateMachine:dn")
    return h


def test_a_receipt_event_runs_the_match(handler, pass1):
    event = {"id": "7f3c-evt", "source": "truemargin.receiving", "detail-type": "Receipt stored",
             "detail": {"poNumber": "PO-1042", "taskIds": [TASK_1], "closed": True}}
    out = handler.on_receipt(event)
    assert (out["status"], out["outcome"], out["exceptionsRaised"]) == (
        "ok", "new", ["match:PO-1042:2:quantity_short"])
    assert handler.on_receipt(event)["outcome"] == "unchanged"          # delivered twice, matched once
    assert pass1.execute("SELECT trigger, triggered_by FROM matching.match_run") == [
        {"trigger": "receipt", "triggered_by": "event:7f3c-evt"}]
    assert handler.on_receipt({"detail": {"poNumber": "PO-0988"}}) == {"status": "skipped"}
    assert handler.on_receipt({"detail": {}}) == {"status": "skipped"}


def test_the_api_reads_and_runs_the_match(handler):
    def call(method, po):
        return handler.api({"routeKey": f"{method} /matches/{{poNumber}}", "pathParameters": {"poNumber": po},
                            "requestContext": {"authorizer": {"iam": {"userArn": CLERK}}}})
    empty = json.loads(call("GET", "po-1042")["body"])
    assert empty["lines"] == [] and empty["lastRun"] is None
    res = call("POST", "po-1042")
    assert res["statusCode"] == 200
    body = json.loads(res["body"])
    assert body["run"]["outcome"] == "new" and body["matched"] is False
    assert [(ln["sku"], ln["status"]) for ln in body["lines"]] == [("OAK-SIDE-NAT", "matched"),
                                                                  ("LAMP-CER-SAGE", "short")]
    assert body["lastRun"]["triggered_by"] == CLERK
    assert json.loads(call("POST", "PO-1042")["body"])["run"]["outcome"] == "unchanged"
    assert json.loads(call("GET", "PO-1042")["body"])["lines"] == body["lines"]
    assert call("GET", "PO-0988")["statusCode"] == 404
    assert handler.api({"routeKey": "DELETE /matches/{poNumber}", "pathParameters": {"poNumber": "PO-1042"}})[
        "statusCode"] == 404


# ---- the poll publishes the receipt event -----------------------------------------------------------------

def test_the_poll_publishes_one_event_per_po_before_moving_its_cursor(billed):
    sent = []
    from integrations.cin7 import client as c7, poll
    from integrations.cin7.client import Cin7Client
    from tests.db.test_receiving import CREDS
    from tests.support.replay import ReplayTransport
    rec = load_json("cin7/poll_2026-11-24.json")
    out = poll.poll(billed, Cin7Client(CREDS, ReplayTransport(rec, c7.BASE_URL), sleep=lambda s: None),
                    datetime.fromisoformat(rec["now"]), publish=sent.extend)
    assert out["published"] == ["PO-1042"]
    assert sent == [{"poNumber": "PO-1042", "taskIds": [TASK_1], "closed": True, "polledAt": rec["now"]}]

    def broken(_events):
        raise RuntimeError("EventBridge refused")
    rec2 = load_json("cin7/poll_2026-11-25.json")
    rec2["exchanges"] = rec2["exchanges"][1:]
    with pytest.raises(RuntimeError):
        poll.poll(billed, Cin7Client(CREDS, ReplayTransport(rec2, c7.BASE_URL), sleep=lambda s: None),
                  datetime.fromisoformat(rec2["now"]), publish=broken)
    # the cursor did not move, so the next poll asks again and publishes again
    assert receiving_repo.get_cursor(billed, "cin7", "purchases") == datetime.fromisoformat(rec["now"]).astimezone(
        timezone.utc)


def test_the_poll_lambda_puts_receipt_events_on_the_bus(billed, monkeypatch):
    import boto3
    from botocore.stub import Stubber
    import lambdas.cin7_poll.handler as h
    from integrations.cin7 import client as c7
    from integrations.cin7.client import Cin7Client
    from tests.db.test_receiving import CREDS
    from tests.support.replay import ReplayTransport
    sm = boto3.client("secretsmanager", region_name="us-east-1")
    ev = boto3.client("events", region_name="us-east-1")
    monkeypatch.setattr(h, "_db", billed)
    monkeypatch.setattr(h, "_secrets", sm)
    monkeypatch.setattr(h, "_events", ev)
    monkeypatch.setenv("CIN7_SECRET_ARN", "arn:aws:secretsmanager:us-east-1:111122223333:secret:truemargin/cin7-core")
    monkeypatch.setenv("EVENT_BUS_NAME", "default")
    rec = load_json("cin7/poll_2026-11-24.json")
    with Stubber(sm) as s1, Stubber(ev) as s2:
        s1.add_response("get_secret_value", {"SecretString": json.dumps(
            {"account_id": "acct-0f3c9a", "application_key": "k3y-that-must-never-be-logged"})})
        detail = json.dumps({"poNumber": "PO-1042", "taskIds": [TASK_1], "closed": True, "polledAt": rec["now"]})
        s2.add_response("put_events", {"FailedEntryCount": 0, "Entries": [{"EventId": "e1"}]},
                        {"Entries": [{"Source": "truemargin.receiving", "DetailType": "Receipt stored",
                                      "EventBusName": "default", "Detail": detail}]})
        out = h.handler({"source": "schedule"}, client=Cin7Client(CREDS, ReplayTransport(rec, c7.BASE_URL)),
                        now=datetime.fromisoformat(rec["now"]))
    assert out["status"] == "ok" and out["published"] == ["PO-1042"]


def test_a_refused_event_fails_the_poll(monkeypatch):
    import boto3
    from botocore.stub import Stubber
    import lambdas.cin7_poll.handler as h
    ev = boto3.client("events", region_name="us-east-1")
    monkeypatch.setattr(h, "_events", ev)
    monkeypatch.setenv("EVENT_BUS_NAME", "default")
    with Stubber(ev) as s:
        s.add_response("put_events", {"FailedEntryCount": 1, "Entries": [
            {"ErrorCode": "InternalFailure", "ErrorMessage": "try again"}]})
        with pytest.raises(RuntimeError, match="InternalFailure"):
            h.publish([{"poNumber": "PO-1042"}])
