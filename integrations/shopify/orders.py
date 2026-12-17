"""Shopify order nodes to order lines. When was each customer promised their order?

A preorder app writes the promised date on the order as a custom attribute; we read
``Estimated ship date`` (YYYY-MM-DD). Without one, the store's own promise applies: ship within
``handling_days`` of the order.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from truemargin.logistics.order_impact import OrderLine

PROMISE_KEYS = ("Estimated ship date", "estimated_ship_date", "Ships by")
DEFAULT_HANDLING_DAYS = 3


def promised_on(node: dict, handling_days: int = DEFAULT_HANDLING_DAYS) -> date:
    attrs = {a.get("key"): a.get("value") for a in node.get("customAttributes") or []}
    for k in PROMISE_KEYS:
        v = attrs.get(k)
        if v:
            try:
                return date.fromisoformat(v.strip()[:10])
            except ValueError:
                continue
    return created_at(node).date() + timedelta(days=handling_days)


def created_at(node: dict) -> datetime:
    return datetime.fromisoformat(node["createdAt"].replace("Z", "+00:00"))


def order_lines(nodes: list[dict], skus: set[str], handling_days: int = DEFAULT_HANDLING_DAYS) -> list[OrderLine]:
    out = []
    for n in nodes:
        promise = promised_on(n, handling_days)
        for li in (n.get("lineItems") or {}).get("nodes") or []:
            sku, qty = li.get("sku"), int(li.get("unfulfilledQuantity") or 0)
            if sku in skus and qty > 0:
                out.append(OrderLine(n["id"], n["name"], created_at(n), sku, qty, promise))
    return out
