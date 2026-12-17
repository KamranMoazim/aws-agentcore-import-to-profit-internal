"""Payment runs on the running example: what gets paid, what waits, and why."""
from datetime import date, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.support import payments_example as px
from truemargin.money import Money
from truemargin.payments import codec, runs
from truemargin.payments.model import PayeeAccount, Rail, SourceKind

NOV2 = date(2026, 11, 2)


def deposits_run():
    return runs.build_run("PR-2026-09-04", date(2026, 9, 4), px.payables(), px.accounts(),
                          discrepancies=px.discrepancies())


def balances_run(**kw):
    args = dict(discrepancies=px.discrepancies(), in_flight={"PO-1042/deposit", "PO-1043/deposit"},
                include={"PO-1043/balance"})
    args.update(kw)
    return runs.build_run("PR-2026-11-02", NOV2, px.payables(), px.accounts(), **args)


def item(run, key):
    return next(i for i in run.items if i.item_key == key)


def test_payables_come_from_the_po_terms_to_the_cent():
    p = {x.source_ref: x for x in px.payables()}
    assert p["PO-1042/deposit"].amount == Money.of("4152.00", "USD")
    assert p["PO-1042/balance"].amount == Money.of("9688.00", "USD")
    assert p["PO-1043/deposit"].amount == Money.of("13290.00", "CNY")
    assert p["PO-1043/balance"].amount == Money.of("31010.00", "CNY")
    assert p["PO-1042/deposit"].due_date == date(2026, 9, 1)          # on order
    assert p["PO-1042/balance"].due_date == date(2026, 10, 30)        # the B/L copy came in
    assert p["PO-1043/balance"].due_date is None                      # no B/L copy yet


def test_deposit_memo_names_the_po_not_an_invoice_that_does_not_exist_yet():
    p = {x.source_ref: x for x in px.payables()}
    assert p["PO-1042/deposit"].memo == "PO-1042 deposit 30%"
    assert p["PO-1042/balance"].memo == "PO-1042 balance 70% (LY-CI-260918)"


def test_deposit_run_prepares_two_factory_wires():
    run = deposits_run()
    assert [(i.item_key, i.rail, i.ready) for i in run.items] == [
        ("PO-1042/deposit", Rail.WIRE_INSTRUCTION, True), ("PO-1043/deposit", Rail.WIRE_INSTRUCTION, True)]
    assert run.totals() == {"USD": Money.of("4152.00", "USD"), "CNY": Money.of("13290.00", "CNY")}
    skipped = {s.source_ref: s.reason.split(":")[0] for s in run.skipped}
    assert skipped["PO-1043/balance"] == "waiting" and skipped["PO-1042/balance"] == "not_due"


def test_balance_run_pays_only_the_clean_broker_bill():
    run = balances_run()
    assert [i.item_key for i in run.ready] == ["BILL/KEYSTONE/KCB264471"]
    assert run.totals() == {"USD": Money.of("510.00", "USD")}
    assert item(run, "BILL/KEYSTONE/KCB264471").rail == Rail.ACH


def test_planted_balance_before_the_bl_copy_is_held():
    held = item(balances_run(), "PO-1043/balance")
    assert [h.code for h in held.holds] == ["awaiting_bl_copy"]
    assert held.amount == Money.of("31010.00", "CNY")


def test_balance_not_asked_for_and_without_bl_copy_just_waits():
    run = balances_run(include=set())
    assert "PO-1043/balance" not in [i.item_key for i in run.items]
    assert any(s.source_ref == "PO-1043/balance" and s.reason.startswith("waiting") for s in run.skipped)


def test_planted_short_packed_lamps_hold_the_fsly_balance():
    held = item(balances_run(), "PO-1042/balance")
    assert [h.code for h in held.holds] == ["open_document_discrepancy"]
    assert "100 invoiced, 95 packed" in held.holds[0].message
    lamp = px.po("PO-1042").lines[1].unit_price
    assert runs.suggested_short_pay(held.amount, lamp, 5) == Money.of("9578.00", "USD")


def test_planted_bank_change_from_an_email_holds_bluewater():
    held = item(balances_run(), "BILL/BLUEWATER/BWFINV263390")
    codes = [h.code for h in held.holds]
    assert codes == ["bank_details_unverified", "no_bank_recipient"]
    assert "from email 3 days before this run" in held.holds[0].message


def test_planted_duplicate_bill_is_caught_by_its_number():
    run = balances_run()
    dups = [s for s in run.skipped if s.reason.startswith("duplicate_bill")]
    assert len(dups) == 1 and "'KCB 26 4471'" in dups[0].reason
    assert sum(1 for i in run.items if i.item_key == "BILL/KEYSTONE/KCB264471") == 1


def test_deposits_already_paid_are_not_paid_again():
    reasons = {s.source_ref: s.reason for s in balances_run().skipped}
    assert reasons["PO-1042/deposit"].startswith("already_in_a_run")
    assert reasons["PO-1043/deposit"].startswith("already_in_a_run")


def test_bill_not_due_inside_a_week_waits():
    reasons = {s.source_ref: s.reason for s in balances_run().skipped}
    assert reasons["BILL/KEYSTONE/KCB264520"] == "not_due: due 2026-12-04"


def test_asking_to_pay_a_bill_early_is_allowed_with_a_warning():
    run = balances_run(include={"BILL/KEYSTONE/KCB264520"})
    early = item(run, "BILL/KEYSTONE/KCB264520")
    assert early.ready and early.warnings == ("paid 32 days before it is due",)


def test_same_amount_different_number_soon_after_is_a_possible_duplicate():
    p = px.payables() + [runs.bill_payable("KEYSTONE", "KCB-26-4479", date(2026, 10, 29), date(2026, 11, 4),
                                           Money.of("510.00", "USD"), "ISF filing")]
    run = runs.build_run("PR-2026-11-02", NOV2, p, px.accounts(), in_flight={"PO-1042/deposit", "PO-1043/deposit"})
    assert [h.code for h in item(run, "BILL/KEYSTONE/KCB264479").holds] == ["possible_duplicate"]


def test_verified_change_after_callback_pays_with_a_warning():
    accts = px.accounts()
    b = accts["BLUEWATER"]
    accts["BLUEWATER"] = PayeeAccount(**{**b.__dict__, "verified_by": "oakline-controller",
                                          "verified_at": datetime(2026, 11, 1, tzinfo=timezone.utc),
                                          "mercury_recipient_id": "9a1d7e55-3c2b-4f8e-a6d0-1b2c3d4e5f61"})
    run = runs.build_run("PR-2026-11-02", NOV2, px.payables(), accts, in_flight={"PO-1042/deposit"})
    bw = item(run, "BILL/BLUEWATER/BWFINV263390")
    assert bw.ready and bw.warnings == ("BLUEWATER bank details changed 3 days ago (verified by oakline-controller)",)


def test_self_verified_bank_details_count_as_unverified():
    b = px.accounts()["BLUEWATER"]
    same = PayeeAccount(**{**b.__dict__, "verified_by": b.entered_by, "verified_at": b.entered_at})
    assert not same.verified


def test_ach_is_dollars_only_and_cny_is_never_ach():
    acct = PayeeAccount("DGBW", 2, Rail.ACH, "USD", "2093", "x", datetime(2026, 8, 1, tzinfo=timezone.utc),
                        "supplier_file", mercury_recipient_id="r", verified_by="y",
                        verified_at=datetime(2026, 8, 2, tzinfo=timezone.utc))
    run = runs.build_run("PR-2026-09-04", date(2026, 9, 4), px.payables(), {**px.accounts(), "DGBW": acct})
    codes = [h.code for h in item(run, "PO-1043/deposit").holds]
    assert codes == ["currency_mismatch", "ach_is_usd_only"]


def test_no_account_on_file_is_a_hold_not_a_crash():
    run = runs.build_run("PR-2026-09-04", date(2026, 9, 4), px.payables(), {})
    assert {h.code for i in run.items for h in i.holds} == {"no_bank_account"}


def test_same_run_and_item_always_give_the_same_idempotency_key():
    a, b = balances_run(), balances_run()
    assert [i.idempotency_key for i in a.items] == [i.idempotency_key for i in b.items]
    assert item(a, "BILL/KEYSTONE/KCB264471").idempotency_key == "truemargin:PR-2026-11-02:BILL/KEYSTONE/KCB264471"
    other = runs.build_run("PR-2026-11-02-B", NOV2, px.payables(), px.accounts())
    assert item(other, "BILL/KEYSTONE/KCB264471").idempotency_key != item(a, "BILL/KEYSTONE/KCB264471").idempotency_key


@pytest.mark.parametrize("ref", ["PR-2026-11-2", "2026-11-02", "PR-2026-11-02-toolongsuffix", "pr-2026-11-02"])
def test_run_reference_shape(ref):
    with pytest.raises(runs.RunError):
        runs.build_run(ref, NOV2, [], {})


@pytest.mark.parametrize("a,b", [("KCB-26-4471", "KCB 26 4471"), ("kcb-26-4471 ", "KCB264471"),
                                 ("BWF/INV/26/3390", "bwf-inv-26-3390")])
def test_invoice_numbers_normalize_to_one_bill(a, b):
    assert runs.bill_ref("KEYSTONE", a) == runs.bill_ref("KEYSTONE", b)


def test_run_json_shows_holds_and_skips():
    out = codec.run_to_json(balances_run())
    assert out["ready_totals"] == {"USD": "510.00"}
    assert {i["item_key"]: [h["code"] for h in i["holds"]] for i in out["items"] if not i["ready"]} == {
        "PO-1042/balance": ["open_document_discrepancy"], "PO-1043/balance": ["awaiting_bl_copy"],
        "BILL/BLUEWATER/BWFINV263390": ["bank_details_unverified", "no_bank_recipient"]}


@given(total_cents=st.integers(min_value=1, max_value=10**10), deposit_bp=st.integers(min_value=1, max_value=9999))
def test_instalments_always_add_back_to_the_po_total(total_cents, deposit_bp):
    po = px.po("PO-1043")
    line = po.lines[0].__class__(1, "BW-TH-13017", "throw", 1, "PC", Money(total_cents, "CNY"))
    terms = (po.terms[0].__class__("deposit", deposit_bp, po.terms[0].due),
             po.terms[1].__class__("balance", 10000 - deposit_bp, po.terms[1].due))
    p = po.__class__(**{**po.__dict__, "lines": (line,), "terms": terms})
    pays = runs.payables_from_po(p, "DGBW", bl_copy_received=date(2026, 10, 30))
    assert sum(x.amount.minor for x in pays) == total_cents
    assert all(x.amount.minor >= 0 for x in pays)


@given(st.lists(st.tuples(st.sampled_from(["KEYSTONE", "BLUEWATER"]), st.integers(1, 9999),
                          st.integers(1, 500_000), st.integers(0, 40)), max_size=15))
def test_every_payable_is_paid_held_or_skipped_and_ready_totals_add_up(bills):
    payables = [runs.bill_payable(payee, f"INV-{n}", date(2026, 10, 20), date(2026, 10, 25) + timedelta(days=d),
                                  Money(cents, "USD"), "bill") for payee, n, cents, d in bills]
    run = runs.build_run("PR-2026-11-02", NOV2, payables, px.accounts())
    assert len(run.items) + len(run.skipped) == len(payables)
    assert len({i.item_key for i in run.items}) == len(run.items)
    total = sum(i.amount.minor for i in run.ready)
    assert run.totals().get("USD", Money.zero("USD")).minor == total
    assert all(i.source_kind == SourceKind.BILL for i in run.items)
