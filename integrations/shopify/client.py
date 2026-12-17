"""Shopify Admin GraphQL client, read-only, for the calls TrueMargin needs.

    endpoint  https://{shop}.myshopify.com/admin/api/{version}/graphql.json
    auth      X-Shopify-Access-Token: the custom app's Admin API token
    scopes    read_orders, read_products, read_inventory
    paging    first/after with pageInfo { hasNextPage endCursor }
    limits    a cost per query against a leaky bucket. A query over the bucket comes back
              HTTP 200 with errors[].extensions.code == "THROTTLED" and the bucket's state in
              extensions.cost.throttleStatus: wait until enough has leaked back, then retry.

No customer fields are asked for. An order is named by its order name ("#1042"), and the
customer's name and email stay in Shopify, where a person can open the order.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from typing import Callable, Iterator

from integrations.http import HttpError, Transport, urllib_transport

API_VERSION = "2026-10"
MAX_PAGES = 20
MAX_THROTTLE_RETRIES = 3

OPEN_ORDERS = """
query OpenOrders($first: Int!, $after: String, $query: String!) {
  orders(first: $first, after: $after, query: $query, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      createdAt
      displayFulfillmentStatus
      tags
      customAttributes { key value }
      lineItems(first: 50) {
        nodes { sku quantity unfulfilledQuantity }
      }
    }
  }
}
""".strip()

VARIANT_STOCK = """
query VariantStock($first: Int!, $after: String, $query: String!) {
  productVariants(first: $first, after: $after, query: $query) {
    pageInfo { hasNextPage endCursor }
    nodes { sku inventoryQuantity }
  }
}
""".strip()


class GraphQLError(RuntimeError):
    def __init__(self, errors: list[dict]):
        super().__init__("; ".join(e.get("message", "?") for e in errors)[:500])
        self.errors = errors

    @property
    def throttled(self) -> bool:
        return any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in self.errors)


@dataclass(frozen=True)
class Throttle:
    requested: float
    available: float
    restore_rate: float

    def wait_s(self) -> float:
        if self.restore_rate <= 0:
            return 1.0
        return max(math.ceil((self.requested - self.available) / self.restore_rate), 1)


def sku_query(skus: list[str]) -> str:
    """Shopify search syntax: sku:A OR sku:B. Quotes keep a SKU with a dash or colon whole."""
    if not skus:
        raise ValueError("no SKUs to search for")
    return " OR ".join(f'sku:"{s}"' for s in sorted(set(skus)))


class Shopify:
    def __init__(self, shop: str, token: str, transport: Transport | None = None, *,
                 version: str = API_VERSION, sleep: Callable[[float], None] = time.sleep):
        if not token:
            raise ValueError("Shopify access token is empty")
        shop = shop.strip().lower().removeprefix("https://").split("/")[0]
        if not shop.endswith(".myshopify.com"):
            shop = f"{shop}.myshopify.com"
        self.url = f"https://{shop}/admin/api/{version}/graphql.json"
        self._token = token
        self._send = transport or urllib_transport()
        self._sleep = sleep

    def __repr__(self) -> str:                      # the token never shows up in a log line
        return f"Shopify({self.url!r})"

    def query(self, query: str, variables: dict) -> dict:
        body = json.dumps({"query": query, "variables": variables}).encode()
        for attempt in range(MAX_THROTTLE_RETRIES + 1):
            r = self._send("POST", self.url, {"X-Shopify-Access-Token": self._token,
                                              "Content-Type": "application/json",
                                              "Accept": "application/json"}, body)
            if r.status == 429 and attempt < MAX_THROTTLE_RETRIES:
                self._sleep(float(r.headers.get("Retry-After", "2") or 2))
                continue
            if r.status != 200:
                raise HttpError(r.status, r.body, self.url)
            doc = r.json()
            errors = doc.get("errors") or []
            if errors:
                err = GraphQLError(errors)
                if err.throttled and attempt < MAX_THROTTLE_RETRIES:
                    self._sleep(_throttle(doc).wait_s())
                    continue
                raise err
            return doc["data"]
        raise AssertionError("unreachable")

    def _pages(self, query: str, root: str, search: str, first: int) -> Iterator[dict]:
        after = None
        for _ in range(MAX_PAGES):
            conn = self.query(query, {"first": first, "after": after, "query": search})[root]
            yield from conn["nodes"]
            if not conn["pageInfo"]["hasNextPage"]:
                return
            after = conn["pageInfo"]["endCursor"]
        raise RuntimeError(f"more than {MAX_PAGES} pages of {root}: narrow the search")

    def open_orders(self, skus: list[str], first: int = 50) -> list[dict]:
        """Open, not fully shipped orders with a line for any of these SKUs, oldest first."""
        search = f"status:open AND (fulfillment_status:unshipped OR fulfillment_status:partial) AND ({sku_query(skus)})"
        return list(self._pages(OPEN_ORDERS, "orders", search, first))

    def stock(self, skus: list[str], first: int = 100) -> dict[str, int]:
        """Units available per SKU across the store's locations, as Shopify counts them."""
        out: dict[str, int] = {}
        wanted = set(skus)
        for v in self._pages(VARIANT_STOCK, "productVariants", sku_query(skus), first):
            if v.get("sku") in wanted:
                out[v["sku"]] = out.get(v["sku"], 0) + int(v.get("inventoryQuantity") or 0)
        return out


def _throttle(doc: dict) -> Throttle:
    cost = (doc.get("extensions") or {}).get("cost") or {}
    ts = cost.get("throttleStatus") or {}
    return Throttle(float(cost.get("requestedQueryCost") or 0), float(ts.get("currentlyAvailable") or 0),
                    float(ts.get("restoreRate") or 50))
