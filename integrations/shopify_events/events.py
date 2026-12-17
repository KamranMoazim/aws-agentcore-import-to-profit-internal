"""Shopify webhooks delivered through Amazon EventBridge (the Shopify partner event source).

Shopify puts each webhook on a partner event bus in your AWS account. The event looks like:

    source:       aws.partner/shopify.com/<app id>/<event source name>
    detail-type:  shopifyWebhook
    detail:       {"metadata": {X-Shopify-* headers}, "payload": <the REST resource JSON>}

There is no HMAC to check: the event reaches the bus only through AWS, from the partner source
the app was set up with, and the rule on that bus is what lets it in. What still matters:

- The same webhook can arrive twice (X-Shopify-Webhook-Id repeats). Orders are keyed by the
  order id, refunds by the refund id, so a second delivery changes nothing.
- Topics arrive out of order. A refund can come before its order has been processed; it waits.
- Amounts are strings in the shop's currency ("189.00"). Tax is in its own fields and stays out.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from truemargin import ledger, margin
from truemargin.money import Money

PARTNER_PREFIX = "aws.partner/shopify.com/"
DETAIL_TYPE = "shopifyWebhook"
ORDERS_CREATE, REFUNDS_CREATE = "orders/create", "refunds/create"
TOPICS = (ORDERS_CREATE, REFUNDS_CREATE)


class NotShopify(ValueError):
    pass


@dataclass(frozen=True)
class Webhook:
    topic: str
    shop: str
    webhook_id: str
    api_version: str
    triggered_at: str
    payload: dict

    @property
    def event_id(self) -> str:
        return f"shopify:{self.webhook_id}"


def _header(meta: dict, name: str) -> str | None:
    """Header names as Shopify sends them, case aside."""
    for k, v in meta.items():
        if k.lower() == name.lower():
            return str(v)
    return None


def from_eventbridge(ev: dict) -> Webhook:
    source = str(ev.get("source") or "")
    if not source.startswith(PARTNER_PREFIX) or ev.get("detail-type") != DETAIL_TYPE:
        raise NotShopify(f"{source!r} / {ev.get('detail-type')!r} is not a Shopify webhook")
    detail = ev.get("detail") or {}
    meta, payload = detail.get("metadata") or {}, detail.get("payload")
    topic = _header(meta, "X-Shopify-Topic")
    if not topic or not isinstance(payload, dict):
        raise ledger.Invalid("Shopify webhook without a topic or a payload")
    return Webhook(topic, _header(meta, "X-Shopify-Shop-Domain") or "", _header(meta, "X-Shopify-Webhook-Id") or ev["id"],
                   _header(meta, "X-Shopify-API-Version") or "", _header(meta, "X-Shopify-Triggered-At") or "",
                   payload)


def _money(value, currency: str) -> Money:
    if value is None or value == "":
        return Money(0, currency)
    return Money.of(Decimal(str(value)), currency)


def _allocated(items: list[dict] | None, currency: str) -> Money:
    return sum((_money(a.get("amount"), currency) for a in items or []), Money(0, currency))


def order(payload: dict) -> margin.Order:
    """A Shopify order as TrueMargin needs it. Line discounts are the order's discount
    allocations on that line (Shopify has already spread an order-level code over the lines)."""
    try:
        cur = payload["currency"]
        lines = []
        for li in payload["line_items"]:
            lines.append(margin.OrderLine(
                str(li["id"]), li.get("sku") or None, int(li["quantity"]), _money(li["price"], cur),
                _allocated(li.get("discount_allocations"), cur), bool(li.get("requires_shipping", True))))
        shipping = Money(0, cur)
        for sl in payload.get("shipping_lines") or []:
            if sl.get("discounted_price") is not None:
                shipping += _money(sl["discounted_price"], cur)
            else:
                shipping += _money(sl.get("price"), cur) - _allocated(sl.get("discount_allocations"), cur)
        return margin.Order(str(payload["id"]), payload["name"], datetime.fromisoformat(payload["created_at"]),
                            tuple(lines), shipping, cur, bool(payload.get("test", False)))
    except KeyError as e:
        raise ledger.Invalid(f"Shopify order: {e.args[0]} is missing") from e


@dataclass(frozen=True)
class Refund:
    refund_id: str
    order_id: str
    created_at: datetime
    amount: Money            # goods and shipping given back, before tax
    units: tuple[tuple[str, int], ...]    # (line_id, quantity) refunded

    @property
    def on(self) -> date:
        return self.created_at.date()


def refund(payload: dict, currency: str) -> Refund:
    """What a refund gave back, without tax: refunded lines' subtotals plus any shipping refund.
    The transactions say what went back to the card, tax included, so they aren't used."""
    try:
        goods = sum((_money(r.get("subtotal"), currency) for r in payload.get("refund_line_items") or []),
                    Money(0, currency))
        shipping = sum((Money(abs(_money(a.get("amount"), currency).minor), currency)
                        for a in payload.get("order_adjustments") or [] if a.get("kind") == "shipping_refund"),
                       Money(0, currency))
        units = tuple((str(r["line_item_id"]), int(r["quantity"])) for r in payload.get("refund_line_items") or [])
        return Refund(str(payload["id"]), str(payload["order_id"]), datetime.fromisoformat(payload["created_at"]),
                      goods + shipping, units)
    except KeyError as e:
        raise ledger.Invalid(f"Shopify refund: {e.args[0]} is missing") from e
