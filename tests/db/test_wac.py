"""Day 14 on a real Postgres: SHP-1042 valued at weighted average cost from the match, day 8's
duty and the freight stand-in; the planted second lamp shipment, the late freight bill, the
hotel order beyond stock; the same rules as the pure ones; and the row lock under concurrency."""
import json
import threading
import time
from datetime import date
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from db import duty_repo, fx_repo, matching_repo, sales_repo, wac_repo
from db.executor import DatabaseError, PsycopgExecutor
from integrations.frankfurter.client import Rate
from tests.conftest import DSN, load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_duty import BROKER, DEPARTED, HTS, map_all, store_rates
from tests.db.test_matching import billed, pass1, pass2  # noqa: F401  (fixtures)
from tests.db.test_receiving import asn_ready  # noqa: F401  (fixture)
from truemargin import margin
from truemargin.inventory import landed_stub, wac
from truemargin.inventory.landed_stub import NotReady
from truemargin.money import Money

psycopg = pytest.importorskip("psycopg")

FIXTURE = load_json("example/wac_lamps.json")
LAMP, OAK, T130, T150 = "LAMP-CER-SAGE", "OAK-SIDE-NAT", "THROW-LIN-130", "THROW-LIN-150"
CLERK = "arn:aws:iam::111122223333:user/ap-clerk"


def usd(s: str) -> Money:
    return Money.of(s, "USD")


def ready(db):
    """Everything day 14 reads: SKUs mapped and classified, rates, day 8's departure estimate."""
    map_all(db)
    for sku, h in HTS.items():
        duty_repo.classify(db, sku, h, by=BROKER, basis="broker's advice, example")
    store_rates(db)
    # Dongguan Bluewater's invoice is dated Saturday 2026-10-24: the ECB's rate is Friday's.
    fx_repo.store(db, [Rate(date(2026, 10, 23), "USD", "CNY", Decimal("7.16"))])
    duty_repo.estimate_shipment(db, "SHP-1042", estimated_on=DEPARTED, reason="departure")


@pytest.fixture()
def matched(pass2):
    ready(pass2)
    for po in ("PO-1042", "PO-1043"):
        matching_repo.run(pass2, po, trigger="api", triggered_by=CLERK)
    return pass2


@pytest.fixture()
def valued(matched):
    for po in ("PO-1042", "PO-1043"):
        wac_repo.value_po(matched, po)
    return matched


def pos(db, sku):
    p = wac_repo.position(db, sku)
    return p.on_hand, p.value_minor


def movements(db, sku=None):
    return db.execute("SELECT * FROM inventory.cost_movement WHERE (CAST(:s AS text) IS NULL OR sku = CAST(:s AS text)) "
                      "ORDER BY id", {"s": sku})


def broken(db):
    return db.execute("SELECT * FROM inventory.wac_check")


def exceptions(db):
    return db.execute("SELECT exception_key, type, owner_role, amount_minor FROM ops.exception "
                      "WHERE stage = 'inventory' ORDER BY exception_key")


def shp_1057_landed():
    f = FIXTURE["shp_1057"]
    ln = f["lines"][0]
    s = landed_stub.Shipment(f["shipment_ref"], f["mode"], (landed_stub.SkuLine(
        ln["sku"], ln["received"], ln["damaged"], usd(ln["goods"]), Decimal(ln["volume"]),
        date.fromisoformat(f["invoice_date"]), usd(ln["duty"]), usd(ln["entered"])),),
        date.fromisoformat(f["entry_date"]))
    return landed_stub.estimate(s)[LAMP]


def sell(db, sales):
    for s in sales:
        wac_repo.issue(db, LAMP, s["units"], s["ref"], date.fromisoformat(s["on"]))


def lamp_timeline(db):
    """60 lamps sold, SHP-1057 received, 30 more sold."""
    sell(db, FIXTURE["sales"][:5])
    f = FIXTURE["shp_1057"]
    with db.transaction() as tx:
        wac_repo.receive_layer(tx, shipment_ref=f["shipment_ref"], po_number=f["po_number"], receipt_id=None,
                               external_task_id=f["receipt"], received_on=date.fromisoformat(f["received_on"]),
                               landed=shp_1057_landed(), reason="planted: a second lamp shipment, LCL")
    sell(db, FIXTURE["sales"][5:])


def freight_bill(db):
    b = FIXTURE["freight_bill"]
    return wac_repo.true_up(db, b["shipment_ref"], "freight", usd(b["amount"]), b["event_id"],
                            date.fromisoformat(b["billed_on"]), final=b["final"], by="test")


# ---- schema -----------------------------------------------------------------------------------------

def test_migration_adds_the_valuation_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'inventory'")}
    assert {"inventory.sku_cost", "inventory.cost_movement", "inventory.wac_layer", "inventory.cost_true_up",
            "inventory.wac_check", "inventory.stock_value"} <= tables
    fns = {r["f"] for r in seeded.execute(
        "SELECT p.proname AS f FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'inventory'")}
    assert {"apply_movement", "apply_true_up", "lock_sku"} <= fns


# ---- valuing SHP-1042 ------------------------------------------------------------------------------

def test_nothing_is_valued_before_the_match(pass2):
    ready(pass2)
    with pytest.raises(NotReady, match="three-way match"):
        wac_repo.value_po(pass2, "PO-1042")
    assert movements(pass2) == []


def test_shp_1042_is_valued_at_its_landed_cost(valued):
    assert pos(valued, LAMP) == (95, 302029)
    assert pos(valued, OAK) == (237, 1801865)
    assert pos(valued, T130) == (400, 454576)
    assert pos(valued, T150) == (203, 287263)
    rows = {r["sku"]: r for r in valued.execute("SELECT * FROM inventory.stock_value")}
    assert {k: str(r["unit_cost"]) for k, r in rows.items()} == {
        LAMP: "31.7925", OAK: "76.0281", T130: "11.3644", T150: "14.1509"}
    [lamp] = valued.execute("SELECT * FROM inventory.wac_layer WHERE sku = :s", {"s": LAMP})
    assert (lamp["goods_minor"], lamp["freight_minor"], lamp["duty_minor"], lamp["fees_minor"]) == (
        209000, 28412, 63580, 1037)
    assert lamp["status"] == "estimated" and lamp["version"] == 1 and lamp["is_current"]
    assert broken(valued) == []


def test_damaged_oak_stays_out_of_the_average(valued):
    [oak] = valued.execute("SELECT * FROM inventory.wac_layer WHERE sku = :s", {"s": OAK})
    assert (oak["units_received"], oak["units_damaged"], oak["units_accepted"]) == (240, 3, 237)
    assert (oak["accepted_minor"], oak["quarantine_minor"]) == (1801865, 22808)
    assert int(oak["landed_minor"]) == 1801865 + 22808
    assert pos(valued, OAK)[1] == oak["accepted_minor"]          # the 3 damaged wait for the claim


def test_three_free_throws_lower_the_average(valued):
    [t] = valued.execute("SELECT * FROM inventory.wac_layer WHERE sku = :s", {"s": T150})
    assert t["goods_minor"] == 238827                             # 17,100.00 CNY for 200, at 7.16
    assert t["units_accepted"] == 203
    basis = t["basis"] if isinstance(t["basis"], dict) else json.loads(t["basis"])
    assert "17100.00 CNY at 7.16" in basis["goods"]
    assert wac.Position(T150, 203, 287263).unit_cost < wac.Position(T150, 200, 287263).unit_cost


def test_a_receipt_event_twice_values_once(valued):
    before = len(movements(valued))
    again = wac_repo.value_po(valued, "PO-1042")
    assert {ly["outcome"] for ly in again["layers"]} == {"replayed"}
    assert len(movements(valued)) == before


def test_a_replayed_movement_with_other_numbers_is_refused(valued):
    m = movements(valued, LAMP)[0]
    with pytest.raises(wac_repo.Refused, match="already recorded with other numbers"):
        with valued.transaction() as tx:
            wac_repo._move(tx, LAMP, wac.RECEIPT, m["ref"], 96, 302029, date(2026, 11, 24), "test")


# ---- the planted lamp timeline ----------------------------------------------------------------------

def test_lamps_sold_between_shipments_then_shp_1057_moves_the_average(valued):
    sell(valued, FIXTURE["sales"][:5])
    assert pos(valued, LAMP) == (35, 111274)
    f = FIXTURE["shp_1057"]
    with valued.transaction() as tx:
        out = wac_repo.receive_layer(tx, shipment_ref=f["shipment_ref"], po_number=f["po_number"], receipt_id=None,
                                     external_task_id=f["receipt"], received_on=date(2026, 12, 12),
                                     landed=shp_1057_landed())
    m = out["movement"]
    assert (m["units"], m["value_minor"], m["on_hand_after"], m["value_after"]) == (120, 445226, 155, 556500)
    assert (str(m["wac_before"]), str(m["wac_after"])) == ("31.7926", "35.9032")
    sell(valued, FIXTURE["sales"][5:])
    assert pos(valued, LAMP) == (125, 448790)
    issued = -sum(int(r["value_minor"]) for r in movements(valued, LAMP) if r["kind"] == "issue")
    assert issued == 298465
    assert broken(valued) == []


def test_the_hotel_order_beyond_stock_is_refused_and_ops_hears(valued):
    lamp_timeline(valued)
    h = FIXTURE["refused_order"]
    with pytest.raises(wac_repo.Refused, match="issuing 130, 125 on hand"):
        wac_repo.issue(valued, LAMP, h["units"], h["ref"], date.fromisoformat(h["on"]))
    assert pos(valued, LAMP) == (125, 448790)
    [e] = [e for e in exceptions(valued) if e["type"] == "inventory.oversold"]
    assert e["exception_key"] == f"inventory:{LAMP}:{h['ref']}:oversold" and e["owner_role"] == "ops"


def test_the_late_freight_bill_is_split_between_shelf_and_sold(valued):
    lamp_timeline(valued)
    out = freight_bill(valued)
    assert (out["estimated"], out["actual"], out["variance"]) == ("4200.00", "4485.00", "285.00")
    lines = {ly["sku"]: ly for ly in out["layers"]}
    assert lines[LAMP]["share"] == "19.28"
    assert (lines[LAMP]["toStock"], lines[LAMP]["toSold"]) == ("5.73", "13.55")
    assert lines[LAMP]["wacAfter"] == "35.9490"
    assert (lines[OAK]["share"], lines[OAK]["toStock"], lines[OAK]["toQuarantine"]) == ("247.12", "244.03", "3.09")
    assert lines[OAK]["wacAfter"] == "77.0577"                    # no oak sold: all of it stays on the shelf
    assert Decimal(out["toStock"]) + Decimal(out["toSold"]) + Decimal(out["toQuarantine"]) == Decimal("285.00")
    assert pos(valued, LAMP) == (125, 448790 + 573)
    assert broken(valued) == []
    [row] = valued.execute("SELECT * FROM inventory.cost_true_up")
    assert row["variance_minor"] == 28500 and row["to_sold_minor"] == 1355


def test_the_split_agrees_with_the_pure_rules(valued):
    lamp_timeline(valued)
    [ly] = valued.execute("SELECT layer_key FROM inventory.wac_layer WHERE sku = :s AND shipment_ref = 'SHP-1042'",
                          {"s": LAMP})
    assert wac_repo.still_on_hand(valued, ly["layer_key"]) == Fraction(875, 31)


def test_a_true_up_makes_a_new_layer_version_and_keeps_the_old(valued):
    lamp_timeline(valued)
    freight_bill(valued)
    rows = valued.execute("SELECT version, is_current, freight_minor, status, superseded_by, id FROM inventory.wac_layer "
                          "WHERE sku = :s AND shipment_ref = 'SHP-1042' ORDER BY version", {"s": LAMP})
    assert [(r["version"], r["is_current"], r["freight_minor"], r["status"]) for r in rows] == [
        (1, False, 28412, "estimated"), (2, True, 28412 + 1928, "estimated")]   # duty still estimated
    assert rows[0]["superseded_by"] == rows[1]["id"]


def test_the_same_bill_twice_trues_up_once(valued):
    lamp_timeline(valued)
    freight_bill(valued)
    again = freight_bill(valued)
    assert again["outcome"] == "replayed" and again["toSold"] == "13.55"
    assert len(valued.execute("SELECT 1 AS x FROM inventory.cost_true_up")) == 1
    assert pos(valued, LAMP) == (125, 448790 + 573)


def test_the_duty_true_up_spreads_by_entered_value(valued):
    out = wac_repo.true_up(valued, "SHP-1042", "duty", usd("4600.00"), "es:SHP-1042", date(2026, 12, 2), by="test")
    assert out["estimated"] == "4568.26"                          # day 8's 4,473.86 duty + 94.40 MPF and HMF
    assert out["variance"] == "31.74"
    assert Decimal(out["toStock"]) + Decimal(out["toSold"]) + Decimal(out["toQuarantine"]) == Decimal("31.74")
    assert out["toSold"] == "0.00"                                # nothing sold yet
    status = {r["sku"]: r["status"] for r in valued.execute(
        "SELECT sku, status FROM inventory.wac_layer WHERE is_current")}
    assert status[LAMP] == "estimated"                            # freight is still an estimate


def test_freight_and_duty_final_make_the_layer_final(valued):
    freight_bill(valued)
    wac_repo.true_up(valued, "SHP-1042", "duty", usd("4568.26"), "es:SHP-1042", date(2026, 12, 2), by="test")
    assert {r["status"] for r in valued.execute("SELECT status FROM inventory.wac_layer WHERE is_current")} == {"final"}


def test_an_empty_shelf_sends_the_true_up_to_sold(valued):
    wac_repo.issue(valued, T130, 400, "orders:all", date(2026, 12, 1))
    out = freight_bill(valued)
    t = {ly["sku"]: ly for ly in out["layers"]}[T130]
    assert t["toStock"] == "0.00" and t["toSold"] == t["share"]
    assert pos(valued, T130) == (0, 0)


def test_a_bill_before_anything_is_valued_waits(matched):
    with pytest.raises(NotReady):
        freight_bill(matched)


# ---- the guards ---------------------------------------------------------------------------------

def test_a_writer_that_skips_apply_movement_is_refused(valued):
    with pytest.raises(DatabaseError, match="no movement explains"):
        valued.execute("UPDATE inventory.sku_cost SET on_hand = on_hand + 10, version = version + 1 WHERE sku = :s",
                       {"s": LAMP})
    with pytest.raises(DatabaseError, match="append-only"):
        valued.execute("UPDATE inventory.cost_movement SET value_minor = 0 WHERE sku = :s", {"s": LAMP})
    with pytest.raises(DatabaseError, match="not deleted"):
        valued.execute("DELETE FROM inventory.sku_cost WHERE sku = :s", {"s": LAMP})
    with pytest.raises(DatabaseError, match="not edited"):
        valued.execute("UPDATE inventory.wac_layer SET freight_minor = 0 WHERE sku = :s", {"s": LAMP})
    assert pos(valued, LAMP) == (95, 302029)


def test_the_cost_api_view_shows_layers_and_movements(valued):
    lamp_timeline(valued)
    freight_bill(valued)
    v = wac_repo.cost_view(valued, LAMP)
    assert (v["onHand"], v["value"], v["unitCost"]) == (125, "4493.63", "35.9490")
    assert [(ly["shipment_ref"], ly["version"], ly["is_current"]) for ly in v["layers"]] == [
        ("SHP-1042", 1, False), ("SHP-1042", 2, True), ("SHP-1057", 1, True)]
    assert v["movements"][0]["kind"] == "true_up" and v["movements"][0]["sold"] == "13.55"
    assert len(v["movements"]) == 1 + 5 + 1 + 4 + 1


# ---- the same rules as the pure ones, and as module 4's pool ------------------------------------------

_n = iter(range(10**9))
ops = st.lists(st.one_of(
    st.tuples(st.just("in"), st.integers(1, 300), st.integers(0, 2_000_000)),
    st.tuples(st.just("out"), st.integers(1, 200)),
    st.tuples(st.just("adj"), st.integers(-50, 50), st.integers(0, 50_000))), min_size=1, max_size=15)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops, st.integers(-50_000, 50_000))
def test_postgres_and_the_pure_rules_agree_cent_for_cent(seeded, events, share):
    sku = f"HYP-{next(_n)}"
    book = wac.Book()
    first = None
    for i, e in enumerate(events):
        ref, on = f"m{i}", date(2026, 12, 1)
        try:
            if e[0] == "in":
                m = book.receive(sku, ref, e[1], e[2])
                first = first or m
            elif e[0] == "out":
                book.issue(sku, ref, e[1])
            else:
                book.adjust(sku, ref, e[1], e[2] if e[1] > 0 else 0)
            expect_refused = False
        except wac.Refused:
            expect_refused = True
        kind = {"in": wac.RECEIPT, "out": wac.ISSUE, "adj": wac.ADJUSTMENT}[e[0]]
        value = e[2] if e[0] == "in" or (e[0] == "adj" and e[1] > 0) else 0
        try:
            with seeded.transaction() as tx:
                wac_repo._move(tx, sku, kind, ref, e[1], value, on, "hypothesis")
            assert not expect_refused, f"Postgres took {e} that the rules refuse"
        except wac_repo.Refused:
            assert expect_refused, f"Postgres refused {e} that the rules take"
        assert pos(seeded, sku) == (book.position(sku).on_hand, book.position(sku).value_minor)
    if first is None or book.position(sku).on_hand == 0 and share:
        return
    key = f"HYP:{sku}"
    seeded.execute("""INSERT INTO inventory.wac_layer (layer_key, version, shipment_ref, sku, received_on,
                          units_received, units_damaged, goods_minor, freight_minor, duty_minor, fees_minor,
                          accepted_minor, quarantine_minor, volume, entered_minor, basis, receipt_movement_id, reason)
                      SELECT :k, 1, 'HYP', :s, DATE '2026-12-01', :u, 0, :v, 0, 0, 0, :v, 0, 1, :v, '{}', id, 'test'
                      FROM inventory.cost_movement WHERE sku = :s AND ref = 'm0' AND kind = 'receipt'""",
                   {"k": key, "s": sku, "u": first.units, "v": first.value_minor})
    if not seeded.execute("SELECT 1 AS x FROM inventory.wac_layer WHERE layer_key = :k", {"k": key}):
        return                                     # the first event was not the receipt
    assert wac_repo.still_on_hand(seeded, key) == book.still_on_hand(first)
    try:
        expected = book.true_up(first, "t", share)
    except wac.Refused:
        expected = None
    try:
        [got] = seeded.execute("SELECT * FROM inventory.apply_true_up(:k, 't', CAST(:s AS bigint), DATE '2026-12-02', 'h')",
                               {"k": key, "s": share})
    except DatabaseError:
        got = None
    assert (got is None) == (expected is None)
    if got:
        assert (int(got["value_minor"]), int(got["sold_minor"])) == (expected.value_minor, expected.sold_minor)
    assert broken(seeded) == []


def test_module_4s_pool_and_this_pool_agree_on_the_lamps(valued):
    """Module 4 keeps its own pool (sales.stock_movement) until it switches to apply_movement
    (docs/adr/0014). Fed the same lamps, the two carry the same value at every step."""
    def m4_receive(ref, units, value, on):
        valued.execute("""INSERT INTO sales.stock_movement (sku, kind, ref, units, value_minor, moved_on)
                          VALUES (:s, 'receipt', :r, :u, :v, :d)""", {"s": LAMP, "r": ref, "u": units, "v": value, "d": on})

    def m4_sell(ref, units, on):
        cost, _ = sales_repo.pool(valued, LAMP).take(units)
        valued.execute("""INSERT INTO sales.stock_movement (sku, kind, ref, units, value_minor, moved_on)
                          VALUES (:s, 'sale', :r, :u, :v, :d)""", {"s": LAMP, "r": ref, "u": -units, "v": -cost.minor, "d": on})

    def same():
        p = sales_repo.pool(valued, LAMP)
        assert (p.units, p.value.minor) == pos(valued, LAMP)

    m4_receive("SHP-1042", 95, 302029, date(2026, 11, 24))
    same()
    for s in FIXTURE["sales"][:5]:
        m4_sell(s["ref"], s["units"], s["on"])
        wac_repo.issue(valued, LAMP, s["units"], s["ref"], date.fromisoformat(s["on"]))
        same()
    m4_receive("SHP-1057", 120, 445226, date(2026, 12, 12))
    f = FIXTURE["shp_1057"]
    with valued.transaction() as tx:
        wac_repo.receive_layer(tx, shipment_ref=f["shipment_ref"], po_number=f["po_number"], receipt_id=None,
                               external_task_id=f["receipt"], received_on=date(2026, 12, 12), landed=shp_1057_landed())
    same()
    for s in FIXTURE["sales"][5:]:
        m4_sell(s["ref"], s["units"], s["on"])
        wac_repo.issue(valued, LAMP, s["units"], s["ref"], date.fromisoformat(s["on"]))
        same()
    assert isinstance(sales_repo.pool(valued, LAMP), margin.Pool)


# ---- concurrency: the row lock ------------------------------------------------------------------------

def _conn():
    return psycopg.connect(DSN, autocommit=True)


def _apply(conn, sku, kind, ref, units, value):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM inventory.apply_movement(%s, %s, %s, %s, %s, DATE '2026-12-01', 'thread')",
                    (sku, kind, ref, units, value))


def _run(workers):
    errors = []

    def wrap(fn):
        def go():
            try:
                fn()
            except Exception as e:                      # noqa: BLE001  (collected and asserted)
                errors.append(e)
        return go
    threads = [threading.Thread(target=wrap(w)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return errors


def test_concurrent_receipts_keep_the_average_right(seeded):
    """Eight Lambdas value eight receipts of one SKU at once, each on its own connection."""
    lots = [(10 + i, 10_000 + 1_237 * i) for i in range(8)]
    start = threading.Barrier(len(lots))

    def receiver(i, units, value):
        def go():
            c = _conn()
            try:
                start.wait()
                _apply(c, "LAMP-RACE", "receipt", f"race:{i}", units, value)
            finally:
                c.close()
        return go
    errors = _run([receiver(i, u, v) for i, (u, v) in enumerate(lots)])
    assert errors == []
    assert pos(seeded, "LAMP-RACE") == (sum(u for u, _ in lots), sum(v for _, v in lots))
    rows = movements(seeded, "LAMP-RACE")
    assert sorted(r["version"] for r in rows) == list(range(1, 9))          # one chain, no gaps, no forks
    assert all(r["on_hand_before"] + r["units"] == r["on_hand_after"] for r in rows)
    assert broken(seeded) == []


def test_concurrent_sales_never_sell_stock_twice(seeded):
    seeded.execute("SELECT inventory.apply_movement('LAMP-RACE', 'receipt', 'r', 100, 317925, DATE '2026-12-01', 't')")
    start = threading.Barrier(12)
    taken, refused = [], []

    def seller(i):
        def go():
            c = _conn()
            try:
                start.wait()
                try:
                    _apply(c, "LAMP-RACE", "issue", f"sale:{i}", 10, 0)
                    taken.append(i)
                except psycopg.errors.CheckViolation:
                    refused.append(i)
            finally:
                c.close()
        return go
    assert _run([seller(i) for i in range(12)]) == []
    assert (len(taken), len(refused)) == (10, 2)
    assert pos(seeded, "LAMP-RACE") == (0, 0)
    assert broken(seeded) == []


def test_the_second_writer_waits_for_the_first(seeded):
    seeded.execute("SELECT inventory.apply_movement('LAMP-RACE', 'receipt', 'r0', 10, 10000, DATE '2026-12-01', 't')")
    a, b = _conn(), _conn()
    try:
        b_pid = b.info.backend_pid
        done = threading.Event()
        with a.transaction():
            _apply(a, "LAMP-RACE", "receipt", "r1", 10, 30000)              # holds the SKU's row
            t = threading.Thread(target=lambda: (_apply(b, "LAMP-RACE", "receipt", "r2", 10, 20000), done.set()))
            t.start()
            waited = False
            for _ in range(50):
                rows = seeded.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :p", {"p": b_pid})
                if rows and rows[0]["wait_event_type"] == "Lock":
                    waited = True
                    break
                time.sleep(0.05)
            assert waited, "the second writer did not wait for the row lock"
            assert not done.is_set()
        t.join(10)
        assert done.is_set()
    finally:
        a.close()
        b.close()
    assert pos(seeded, "LAMP-RACE") == (30, 60000)
    assert [str(r["wac_after"]) for r in movements(seeded, "LAMP-RACE")] == ["10.0000", "20.0000", "20.0000"]


def test_other_skus_do_not_wait(seeded):
    seeded.execute("SELECT inventory.apply_movement('LAMP-RACE', 'receipt', 'r0', 10, 10000, DATE '2026-12-01', 't')")
    a, b = _conn(), _conn()
    try:
        with a.transaction():
            _apply(a, "LAMP-RACE", "receipt", "r1", 10, 30000)
            with b.cursor() as cur:
                cur.execute("SET lock_timeout = '1s'")
            _apply(b, "THROW-RACE", "receipt", "r1", 5, 5000)               # not blocked
    finally:
        a.close()
        b.close()
    assert pos(seeded, "THROW-RACE") == (5, 5000)


def test_without_the_lock_a_receipt_is_lost(seeded):
    """What the lock prevents: two writers read the same row, each adds its receipt, the second
    write wins. A plain table with no lock and no chain loses 10 units and 300.00."""
    seeded.execute("CREATE SCHEMA naive_demo")
    seeded.execute("CREATE TABLE naive_demo.sku_cost (sku text PRIMARY KEY, on_hand int, value_minor bigint)")
    seeded.execute("INSERT INTO naive_demo.sku_cost VALUES ('LAMP', 10, 10000)")
    both_read = threading.Barrier(2)

    def naive(units, value):
        def go():
            c = _conn()
            try:
                with c.transaction(), c.cursor() as cur:
                    cur.execute("SELECT on_hand, value_minor FROM naive_demo.sku_cost WHERE sku = 'LAMP'")
                    on_hand, v = cur.fetchone()
                    both_read.wait()
                    cur.execute("UPDATE naive_demo.sku_cost SET on_hand = %s, value_minor = %s WHERE sku = 'LAMP'",
                                (on_hand + units, v + value))
            finally:
                c.close()
        return go
    assert _run([naive(10, 30000), naive(10, 20000)]) == []
    [row] = seeded.execute("SELECT on_hand, value_minor FROM naive_demo.sku_cost")
    assert row["on_hand"] == 20 and row["value_minor"] in (40000, 30000)    # should be 30 units, 60000
    # The same interleaving through apply_movement: the lock serializes it (test above), and a
    # writer that read stale numbers and writes sku_cost directly is refused by the chain.
    seeded.execute("SELECT inventory.apply_movement('LAMP-RACE', 'receipt', 'r0', 10, 10000, DATE '2026-12-01', 't')")
    with pytest.raises(DatabaseError, match="no movement explains"):
        seeded.execute("UPDATE inventory.sku_cost SET on_hand = 20, value_minor = 40000, version = version + 1 "
                       "WHERE sku = 'LAMP-RACE'")


# ---- the Lambda ---------------------------------------------------------------------------------------

def test_the_lambda_values_a_stored_receipt_and_serves_the_cost(matched, monkeypatch):
    from lambdas.wac import handler
    monkeypatch.setattr(handler, "_db", matched)
    ev = {"id": "evt-1", "source": "truemargin.receiving", "detail-type": "Receipt stored",
          "detail": {"poNumber": "PO-1042", "taskIds": [], "closed": True}}
    out = handler.on_event(ev)
    assert out["status"] == "ok" and {ly["outcome"] for ly in out["layers"]} == {"valued"}
    assert handler.on_event(ev)["layers"][0]["outcome"] == "replayed"
    r = handler.api({"routeKey": "GET /inventory/{sku}/cost", "pathParameters": {"sku": "lamp-cer-sage"}})
    body = json.loads(r["body"])
    assert r["statusCode"] == 200 and (body["onHand"], body["unitCost"]) == (95, "31.7925")
    r = handler.api({"routeKey": "GET /inventory/{sku}/cost", "pathParameters": {"sku": "NOPE"}})
    assert r["statusCode"] == 404


def test_the_lambda_retries_a_receipt_before_the_match(pass2, monkeypatch):
    from lambdas.wac import handler
    ready(pass2)
    monkeypatch.setattr(handler, "_db", pass2)
    with pytest.raises(NotReady):
        handler.on_event({"id": "evt-1", "source": "truemargin.receiving", "detail-type": "Receipt stored",
                          "detail": {"poNumber": "PO-1042"}})


def test_the_lambda_trues_up_on_the_freight_bill(valued, monkeypatch):
    from lambdas.wac import handler
    lamp_timeline(valued)
    monkeypatch.setattr(handler, "_db", valued)
    b = FIXTURE["freight_bill"]
    out = handler.on_event({"id": "evt-9", "source": "truemargin", "detail-type": "Freight Billed",
                            "detail": {"event_id": b["event_id"], "shipment_ref": b["shipment_ref"],
                                       "amount": b["amount"], "billed_on": b["billed_on"], "final": True}})
    assert out["status"] == "ok" and out["variance"] == "285.00" and out["toSold"] == "13.55"


def test_a_credit_the_stock_cannot_take_goes_to_the_controller(valued, monkeypatch):
    """A credit note bigger than what the shelf carries is refused by apply_true_up (tested
    with the pure rules above); the Lambda puts it in front of the controller, it does not retry."""
    from lambdas.wac import handler

    def refuse(*a, **k):
        raise wac_repo.Refused("THROW-LIN-130: a credit of 2000 cents is more than the stock's 1136")
    monkeypatch.setattr(handler, "_db", valued)
    monkeypatch.setattr(handler.wac_repo, "true_up", refuse)
    out = handler.on_event({"id": "evt-7", "source": "truemargin", "detail-type": "Freight Billed",
                            "detail": {"event_id": "bill:credit", "shipment_ref": "SHP-1042", "amount": "100.00",
                                       "billed_on": "2026-12-28", "final": True}})
    assert out["status"] == "refused" and "more than the stock" in out["reason"]
    [e] = exceptions(valued)
    assert (e["type"], e["owner_role"], e["amount_minor"]) == ("inventory.true_up_refused", "controller", 10000)


def test_apply_true_up_refuses_a_credit_bigger_than_the_stock(seeded):
    [m] = seeded.execute("SELECT * FROM inventory.apply_movement('X-1', 'receipt', 'r', 2, 100, DATE '2026-12-01', 't')")
    seeded.execute("""INSERT INTO inventory.wac_layer (layer_key, version, shipment_ref, sku, received_on, units_received,
                          units_damaged, goods_minor, freight_minor, duty_minor, fees_minor, accepted_minor,
                          quarantine_minor, volume, entered_minor, basis, receipt_movement_id, reason)
                      VALUES ('L', 1, 'S', 'X-1', DATE '2026-12-01', 2, 0, 100, 0, 0, 0, 100, 0, 1, 100, '{}', :m, 'test')""",
                   {"m": m["id"]})
    with pytest.raises(DatabaseError, match="more than the stock"):
        seeded.execute("SELECT * FROM inventory.apply_true_up('L', 't', -300, DATE '2026-12-02', 't')")
    assert pos(seeded, "X-1") == (2, 100)
