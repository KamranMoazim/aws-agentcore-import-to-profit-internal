"""Day 7: the Shopify Admin GraphQL client against responses in the documented shape."""
import json
from datetime import date

import pytest

from integrations.http import HttpError, Recorded, Response
from integrations.shopify import orders
from integrations.shopify.client import API_VERSION, GraphQLError, Shopify, Throttle, sku_query
from tests.conftest import FIXTURES

SHOP = FIXTURES / "shopify"
SKUS = ["LAMP-CER-SAGE", "OAK-SIDE-NAT", "THROW-LIN-130"]


def shop_route(method, url, headers, body):
    assert method == "POST" and url == f"https://truemargin-test.myshopify.com/admin/api/{API_VERSION}/graphql.json"
    assert headers["X-Shopify-Access-Token"] == "shpat_test_only"
    req = json.loads(body)
    if "productVariants(" in req["query"]:
        return Response(200, (SHOP / "variant_stock.json").read_bytes())
    page = 2 if req["variables"]["after"] else 1
    return Response(200, (SHOP / f"open_orders_page{page}.json").read_bytes())


def client(route=shop_route, sleeps=None):
    return Shopify("truemargin-test", "shpat_test_only", Recorded(route),
                   sleep=(sleeps.append if sleeps is not None else lambda s: None))


def test_open_orders_follow_the_cursor_and_ask_for_no_customer_data():
    c = client()
    nodes = c.open_orders(SKUS)
    assert [n["name"] for n in nodes] == ["#1101", "#1104", "#1107", "#1109", "#1112", "#1115"]
    calls = c._send.calls
    assert len(calls) == 2
    first, second = (json.loads(b) for _, _, _, b in calls)
    assert first["variables"]["after"] is None
    assert second["variables"]["after"] == "eyJsYXN0X2lkIjo1ODAwMDAwMDAxMTA3fQ=="
    assert first["variables"]["query"] == ('status:open AND (fulfillment_status:unshipped OR fulfillment_status:partial)'
                                           ' AND (sku:"LAMP-CER-SAGE" OR sku:"OAK-SIDE-NAT" OR sku:"THROW-LIN-130")')
    for word in ("customer", "email", "phone", "shippingAddress", "billingAddress"):
        assert word not in first["query"]


def test_stock_sums_exact_skus_only():
    assert client().stock(SKUS) == {"OAK-SIDE-NAT": 3, "LAMP-CER-SAGE": -1, "THROW-LIN-130": 2}


def test_shop_name_forms_and_the_token_stays_out_of_repr():
    for name in ("truemargin-test", "TrueMargin-Test.myshopify.com", "https://truemargin-test.myshopify.com/admin"):
        s = Shopify(name, "shpat_test_only")
        assert s.url == f"https://truemargin-test.myshopify.com/admin/api/{API_VERSION}/graphql.json"
        assert "shpat" not in repr(s)
    with pytest.raises(ValueError):
        Shopify("truemargin-test", "")


def test_throttled_waits_what_the_bucket_says_then_retries():
    answers = [Response(200, (SHOP / "throttled.json").read_bytes()), None]

    def route(m, u, h, b):
        r = answers.pop(0)
        return r or Response(200, (SHOP / "variant_stock.json").read_bytes())
    sleeps = []
    assert client(route, sleeps).stock(["OAK-SIDE-NAT"]) == {"OAK-SIDE-NAT": 3}
    assert sleeps == [8]                       # (752 - 12) / 100, rounded up


def test_429_uses_retry_after_and_gives_up_after_three():
    sleeps = []
    c = client(lambda *a: Response(429, b"", {"Retry-After": "1.5"}), sleeps)
    with pytest.raises(HttpError) as e:
        c.stock(["OAK-SIDE-NAT"])
    assert e.value.status == 429 and sleeps == [1.5, 1.5, 1.5]


def test_a_missing_scope_is_an_error_not_an_empty_list():
    c = client(lambda *a: Response(200, (SHOP / "access_denied.json").read_bytes()))
    with pytest.raises(GraphQLError, match="read_orders") as e:
        c.open_orders(SKUS)
    assert not e.value.throttled


def test_too_many_pages_is_an_error():
    page = json.loads((SHOP / "open_orders_page1.json").read_text())
    c = client(lambda *a: Response(200, json.dumps(page).encode()))
    with pytest.raises(RuntimeError, match="pages"):
        c.open_orders(SKUS)


def test_sku_query_and_throttle_maths():
    assert sku_query(["B", "A", "B"]) == 'sku:"A" OR sku:"B"'
    with pytest.raises(ValueError):
        sku_query([])
    assert Throttle(100, 99.5, 50).wait_s() == 1 and Throttle(10, 0, 0).wait_s() == 1.0


def test_order_lines_promises_and_partial_fulfilment():
    nodes = client().open_orders(SKUS)
    lines = orders.order_lines(nodes, set(SKUS))
    got = [(ln.order_name, ln.sku, ln.quantity, ln.promised_on.isoformat()) for ln in lines]
    assert got == [("#1101", "OAK-SIDE-NAT", 2, "2026-11-05"),          # no promise: created + 3 days
                   ("#1104", "OAK-SIDE-NAT", 2, "2026-12-05"), ("#1104", "LAMP-CER-SAGE", 1, "2026-12-05"),
                   ("#1107", "LAMP-CER-SAGE", 2, "2026-12-10"),
                   ("#1109", "THROW-LIN-130", 4, "2026-12-01"),
                   ("#1112", "THROW-LIN-130", 1, "2026-12-07"),          # the candle isn't on the box
                   ("#1115", "LAMP-CER-SAGE", 1, "2026-12-06")]          # only what is still to ship


def test_a_bad_promise_falls_back_to_handling_days():
    node = {"createdAt": "2026-11-10T23:30:00Z",
            "customAttributes": [{"key": "Estimated ship date", "value": "soon"}, {"key": "Ships by", "value": "2026-12-01"}]}
    assert orders.promised_on(node) == date(2026, 12, 1)
    node["customAttributes"] = [{"key": "Estimated ship date", "value": "soon"}]
    assert orders.promised_on(node, handling_days=2) == date(2026, 11, 12)
