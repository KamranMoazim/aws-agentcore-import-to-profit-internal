"""Day 19: Shopify webhooks as the EventBridge partner event source delivers them."""
import copy

import pytest

from integrations.shopify_events import events as shopify
from tests.support.sales import december
from truemargin import ledger
from truemargin.money import Money


def test_every_december_event_is_a_shopify_webhook_with_a_topic():
    hooks = [shopify.from_eventbridge(e) for e in december()]
    assert [h.topic for h in hooks] == ["orders/create"] * 4 + ["refunds/create", "orders/create"]
    assert {h.shop for h in hooks} == {"truemargin-dev.myshopify.com"}
    assert len({h.event_id for h in hooks}) == 6 and all(h.event_id.startswith("shopify:") for h in hooks)


def test_headers_are_read_whatever_their_case():
    e = copy.deepcopy(december()[0])
    meta = e["detail"]["metadata"]
    meta["x-shopify-topic"] = meta.pop("X-Shopify-Topic")
    assert shopify.from_eventbridge(e).topic == "orders/create"


@pytest.mark.parametrize("change", [
    {"source": "truemargin"},
    {"source": "aws.partner/example.com/1/x"},
    {"detail-type": "Order Created"},
])
def test_only_shopify_partner_events_are_taken(change):
    with pytest.raises(shopify.NotShopify):
        shopify.from_eventbridge({**december()[0], **change})


def test_an_event_with_no_payload_is_refused():
    e = copy.deepcopy(december()[0])
    del e["detail"]["payload"]
    with pytest.raises(ledger.Invalid):
        shopify.from_eventbridge(e)


def test_the_refund_is_goods_and_shipping_without_tax():
    h = shopify.from_eventbridge(december()[4])
    r = shopify.refund(h.payload, "USD")
    assert r.amount == Money.of("69.00", "USD")          # the card got 75.12 back, 6.12 of it tax
    assert r.order_id == "6210001004" and r.units == (("62100010041", 1),)


def test_a_shipping_refund_counts():
    h = shopify.from_eventbridge(december()[4])
    p = {**h.payload, "order_adjustments": [{"kind": "shipping_refund", "amount": "-8.95", "tax_amount": "-0.79"}]}
    assert shopify.refund(p, "USD").amount == Money.of("77.95", "USD")


def test_shipping_after_a_shipping_discount():
    h = shopify.from_eventbridge(december()[1])
    p = copy.deepcopy(h.payload)
    p["shipping_lines"] = [{"price": "8.95", "discount_allocations": [{"amount": "8.95"}]}]
    assert shopify.order(p).shipping_charged == Money(0, "USD")


def test_an_order_missing_its_lines_is_refused():
    p = copy.deepcopy(shopify.from_eventbridge(december()[0]).payload)
    del p["line_items"]
    with pytest.raises(ledger.Invalid, match="line_items"):
        shopify.order(p)
