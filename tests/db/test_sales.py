"""Day 19: Shopify orders, margins and the freight true-up against Postgres, through the
posting and sales Lambdas in the order the events arrive."""
import copy
import json

import pytest

from db import fx_repo, ledger_repo, sales_repo
from db.executor import DatabaseError
from tests.conftest import load_json
from tests.support.fx import example_rates
from tests.support.sales import december
from truemargin.money import Money

pytest.importorskip("psycopg")


def shipment():
    return load_json("ledger/shp_1042_events.json")["events"]


def usd(s):
    return Money.of(s, "USD")


def sqs(*envs):
    return {"Records": [{"messageId": f"m{i}", "body": json.dumps(e)} for i, e in enumerate(envs)]}


@pytest.fixture(autouse=True)
def _rates(db):
    fx_repo.store(db, example_rates())


@pytest.fixture()
def lams(db, monkeypatch):
    import lambdas.posting.handler as p
    import lambdas.sales.handler as s
    monkeypatch.setattr(p, "_db", db)
    monkeypatch.setattr(s, "_db", db)
    return p.handler, s.handler


def ok(result):
    return result == {"batchItemFailures": []}


def received(lams):
    """Everything up to the receipt, booked and layered. The freight bill hasn't come."""
    post, sales = lams
    for env in shipment()[:7]:
        assert ok(post(sqs(env)))
    assert ok(sales(sqs(shipment()[6])))


def december_until_the_bill(lams):
    _, sales = lams
    for env in december()[:5]:
        assert ok(sales(sqs(env)))


def the_bill(lams):
    post, sales = lams
    assert ok(post(sqs(shipment()[7])))
    assert ok(sales(sqs(shipment()[7])))


def the_whole_month(lams):
    received(lams)
    december_until_the_bill(lams)
    the_bill(lams)
    assert ok(lams[1](sqs(december()[5])))


def compare(db):
    return {r["name"]: r for r in sales_repo.compare(db)}


def test_orders_sold_before_the_bill_show_both_margins(db, lams):
    the_whole_month(lams)
    c = compare(db)
    assert {n: (r["at_sale_kind"], r["at_sale_minor"], r["now_kind"], r["now_minor"]) for n, r in c.items()} == {
        "#1001": ("estimated", 14432, "final", 14206),
        "#1002": ("estimated", 7015, "final", 7008),
        "#1003": ("estimated", 13700, "final", 13592),
        "#1004": ("estimated", 8096, "final", 8096 - 6900 - 61),
        "#1005": ("final", 11462, "final", 11462)}
    assert [m.cause for m in sales_repo.margins(db, "6210001004")] == ["sale", "refund", "true_up"]


def test_the_split_ties_to_the_variance_the_bill_posted(db, lams):
    the_whole_month(lams)
    t = db.execute("SELECT * FROM sales.true_up")[0]
    bill = ledger_repo.get(db, int(t["bill_entry_id"]))
    posted = sum(ln.signed_usd() for ln in bill.lines if ln.account == "1310")
    assert posted == t["variance_minor"] == 28500
    assert (t["to_cogs_minor"], t["to_inventory_minor"]) == (402, 28098) and t["costs_final"]
    assert int(db.execute("SELECT SUM(share_minor) AS s FROM sales.true_up_line")[0]["s"]) == 402
    assert ledger_repo.balance(db, "5010") == usd("4.02")


def test_stock_ties_to_the_inventory_account_and_the_books_balance(db, lams):
    the_whole_month(lams)
    assert sales_repo.stock_value(db) == ledger_repo.balance(db, "1310")
    tb = ledger_repo.tb_json(ledger_repo.trial_balance(db))
    assert tb["balanced"]
    bal = {a["code"]: a["balance"] for a in tb["accounts"]}
    assert (bal["1100"], bal["4000"], bal["4010"], bal["4020"], bal["4100"]) == (
        "1201.20", "1297.00", "44.70", "69.00", "17.90")


def test_the_average_moves_for_the_next_sale_after_the_true_up(db, lams):
    received(lams)
    december_until_the_bill(lams)
    before = sales_repo.pool(db, "OAK-SIDE-NAT")
    the_bill(lams)
    after = sales_repo.pool(db, "OAK-SIDE-NAT")
    assert after.units == before.units == 237
    assert after.value - before.value == usd("244.03")          # 247.12 for the SKU, 3.09 of it sold


def test_redelivery_changes_nothing(db, lams):
    the_whole_month(lams)
    _, sales = lams
    rows = lambda: [db.execute(f"SELECT count(*) AS n FROM {t}")[0]["n"] for t in (  # noqa: E731
        "sales.shop_order", "sales.order_margin", "sales.refund", "sales.true_up", "sales.stock_movement",
        "ledger.journal_entry")]
    n = rows()
    for env in [*december(), shipment()[6], shipment()[7]]:
        assert ok(sales(sqs(env)))
    again = copy.deepcopy(december()[0])
    again["id"] = "another-delivery"
    again["detail"]["metadata"]["X-Shopify-Webhook-Id"] = "another-webhook-id"
    assert ok(sales(sqs(again)))
    assert rows() == n


def test_events_that_arrive_early_wait(db, lams):
    post, sales = lams
    for env in shipment()[:6]:
        post(sqs(env))
    assert sales(sqs(shipment()[6])) == {"batchItemFailures": [{"itemIdentifier": "m0"}]}    # receipt not booked
    assert sales(sqs(december()[0])) == {"batchItemFailures": [{"itemIdentifier": "m0"}]}    # no stock yet
    assert sales(sqs(december()[4])) == {"batchItemFailures": [{"itemIdentifier": "m0"}]}    # refund before its order
    post(sqs(shipment()[6]))
    assert sales(sqs(shipment()[7])) == {"batchItemFailures": [{"itemIdentifier": "m0"}]}    # bill not booked yet


def test_layers_that_dont_add_up_to_the_receipt_go_to_a_person(db, lams):
    post, sales = lams
    for env in shipment()[:7]:
        post(sqs(env))
    bad = copy.deepcopy(shipment()[6])
    bad["detail"]["layers"][0]["landed"] = "18624.50"
    assert ok(sales(sqs(bad)))
    ex = db.execute("SELECT * FROM ops.exception WHERE type = 'sales_refused'")
    assert len(ex) == 1 and "29,848.46" in ex[0]["title"] and ex[0]["shipment_ref"] == "SHP-1042"
    assert db.execute("SELECT count(*) AS n FROM sales.cost_layer")[0]["n"] == 0


def test_selling_more_than_is_on_hand_goes_to_a_person(db, lams):
    received(lams)
    big = copy.deepcopy(december()[3])
    big["detail"]["payload"]["line_items"][0]["quantity"] = 96
    assert ok(lams[1](sqs(big)))
    assert "selling 96, 95 on hand" in db.execute("SELECT title FROM ops.exception")[0]["title"]
    assert db.execute("SELECT count(*) AS n FROM sales.shop_order")[0]["n"] == 0


def test_test_orders_are_left_out_unless_asked_for(db, lams, monkeypatch):
    received(lams)
    t = copy.deepcopy(december()[0])
    t["detail"]["payload"]["test"] = True
    assert ok(lams[1](sqs(t)))
    assert db.execute("SELECT count(*) AS n FROM sales.shop_order")[0]["n"] == 0
    monkeypatch.setenv("ACCEPT_TEST_ORDERS", "true")
    assert ok(lams[1](sqs(t)))
    assert db.execute("SELECT test FROM sales.shop_order")[0]["test"] is True


def test_margins_are_append_only(db, lams):
    received(lams)
    december_until_the_bill(lams)
    with pytest.raises(DatabaseError, match="keeps every version"):
        db.execute("UPDATE sales.order_margin SET contribution_minor = 0, product_sales_minor = 0 WHERE version = 1")
    with pytest.raises(DatabaseError):
        db.execute("DELETE FROM sales.stock_movement")


def test_the_database_refuses_a_split_that_does_not_tie(db, lams):
    received(lams)
    the_bill(lams)
    bill = db.execute("SELECT bill_entry_id FROM sales.true_up")[0]["bill_entry_id"]
    with pytest.raises(DatabaseError, match="true_up_check"):
        db.execute("""
            INSERT INTO sales.true_up (event_id, shipment_ref, bill_ref, basis, variance_minor, to_cogs_minor,
                                       to_inventory_minor, costs_final, bill_entry_id, trued_up_on)
            VALUES ('x', 'SHP-1042', 'X', 'volume', 100, 40, 59, true, :b, '2026-12-28')""", {"b": bill})


def test_a_bill_with_nothing_sold_keeps_it_all_in_stock(db, lams):
    received(lams)
    the_bill(lams)
    t = db.execute("SELECT * FROM sales.true_up")[0]
    assert (t["to_cogs_minor"], t["to_inventory_minor"], t["entry_id"]) == (0, 28500, None)
    assert sales_repo.stock_value(db) == ledger_repo.balance(db, "1310") == usd("30133.45")
