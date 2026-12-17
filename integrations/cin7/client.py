"""Cin7 Core (formerly DEAR Inventory) External API v2, the calls TrueMargin needs.

    base      https://inventory.dearsystems.com/ExternalApi/v2/
    headers   api-auth-accountid, api-auth-applicationkey   (one pair per connected app)
    paging    Page (from 1) and Limit (up to 1000; we use 100), the reply carries Total
    limit     60 calls in any 60 seconds per account; the 61st gets HTTP 429

    GET purchaseList?Page&Limit&UpdatedSince        purchases changed since a time
    GET advanced-purchase?ID=                       one purchase with its stock received tasks
    GET advanced-purchase/stock?TaskID=             one stock received task (lines only)
    GET ref/productavailability?Page&Limit&Location&Sku   stock on hand per SKU, location, bin

Plain urllib, no SDK: one file to read, one transport to swap in tests. JSON numbers are
parsed as Decimal, so a quantity of 240 or a price of 22.00 never becomes a float.

The application key is a password. It is held in one object whose repr hides it, sent only
as a header, and never put in a log line, an exception message or a return value.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Callable, Iterator, Protocol

BASE_URL = "https://inventory.dearsystems.com/ExternalApi/v2/"
CALLS_PER_MINUTE = 60
PAGE_SIZE = 100
NOT_CONFIGURED = "REPLACE_ME"


class Cin7Error(Exception):
    pass


class AuthFailed(Cin7Error):
    pass


class RateLimited(Cin7Error):
    pass


@dataclass(frozen=True)
class Credentials:
    account_id: str
    application_key: str = field(repr=False)

    def __repr__(self) -> str:
        return f"Credentials(account_id={self.account_id!r}, application_key='****')"

    @property
    def configured(self) -> bool:
        return bool(self.account_id and self.application_key) and NOT_CONFIGURED not in (
            self.account_id, self.application_key)

    @classmethod
    def from_secret_string(cls, text: str) -> "Credentials":
        """The Secrets Manager value: {"account_id": "...", "application_key": "..."}."""
        try:
            d = json.loads(text)
            return cls(str(d["account_id"]).strip(), str(d["application_key"]).strip())
        except (ValueError, KeyError, TypeError) as e:
            # never echo the secret's text back
            raise Cin7Error("the Cin7 secret must be JSON with account_id and application_key") from e


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


class Transport(Protocol):
    def send(self, method: str, url: str, headers: dict[str, str]) -> Response: ...


class UrllibTransport:
    def __init__(self, timeout_s: float = 30.0):
        self.timeout_s = timeout_s

    def send(self, method: str, url: str, headers: dict[str, str]) -> Response:
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:  # noqa: S310 (https base only)
                return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")


def decode(body: bytes):
    return json.loads(body or b"{}", parse_float=Decimal, parse_int=Decimal)


def cin7_time(value: datetime) -> str:
    """UpdatedSince as Cin7 takes it: ISO 8601 to the second, UTC, no offset."""
    return value.strftime("%Y-%m-%dT%H:%M:%S")


class Cin7Client:
    def __init__(self, credentials: Credentials, transport: Transport | None = None, *,
                 base_url: str = BASE_URL, calls_per_minute: int = CALLS_PER_MINUTE, page_size: int = PAGE_SIZE,
                 max_retries: int = 4, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if not base_url.startswith("https://"):
            raise ValueError("Cin7 is only called over https")
        self._creds = credentials
        self.transport = transport or UrllibTransport()
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.calls_per_minute = calls_per_minute
        self.page_size = page_size
        self.max_retries = max_retries
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self.calls = 0

    def __repr__(self) -> str:
        return f"Cin7Client(account_id={self._creds.account_id!r}, base_url={self.base_url!r})"

    # ---- one call ---------------------------------------------------------------------------

    def _throttle(self) -> None:
        """Never send the 61st call inside a 60-second window."""
        now = self._clock()
        while self._calls and now - self._calls[0] >= 60:
            self._calls.popleft()
        if len(self._calls) >= self.calls_per_minute:
            wait = 60 - (now - self._calls[0])
            if wait > 0:
                self._sleep(wait)
            now = self._clock()
            while self._calls and now - self._calls[0] >= 60:
                self._calls.popleft()
        self._calls.append(self._clock())

    def get(self, path: str, params: dict[str, object] | None = None):
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = self.base_url + path + (f"?{query}" if query else "")
        headers = {"api-auth-accountid": self._creds.account_id,
                   "api-auth-applicationkey": self._creds.application_key,
                   "Accept": "application/json"}
        for attempt in range(self.max_retries + 1):
            self._throttle()
            self.calls += 1
            r = self.transport.send("GET", url, headers)
            if r.status == 200:
                return decode(r.body)
            if r.status == 429:
                if attempt == self.max_retries:
                    raise RateLimited(f"GET {path}: still rate limited after {attempt + 1} tries")
                # Someone else on the account (another app, a person's export) may share the window.
                self._sleep(_retry_after(r.headers, default=60.0))
                self._calls.clear()
                continue
            if r.status in (500, 502, 503, 504):
                if attempt == self.max_retries:
                    raise Cin7Error(f"GET {path}: HTTP {r.status} after {attempt + 1} tries")
                self._sleep(min(2 ** attempt, 30))
                continue
            if r.status in (401, 403):
                raise AuthFailed(f"GET {path}: HTTP {r.status}, check the account id and application key")
            raise Cin7Error(f"GET {path}: HTTP {r.status}: {_snippet(r.body)}")
        raise Cin7Error("unreachable")

    def pages(self, path: str, list_key: str, params: dict[str, object] | None = None) -> Iterator[dict]:
        page = 1
        seen = 0
        while True:
            data = self.get(path, {"Page": page, "Limit": self.page_size, **(params or {})})
            rows = data.get(list_key) or []
            yield from rows
            seen += len(rows)
            total = int(data.get("Total") or 0)
            if not rows or seen >= total:
                return
            page += 1

    # ---- the calls TrueMargin uses ------------------------------------------------------------

    def purchase_list(self, updated_since: datetime | None = None) -> Iterator[dict]:
        params = {"UpdatedSince": cin7_time(updated_since)} if updated_since else {}
        return self.pages("purchaseList", "PurchaseList", params)

    def advanced_purchase(self, purchase_id: str) -> dict:
        return self.get("advanced-purchase", {"ID": purchase_id})

    def stock_received(self, task_id: str) -> dict:
        return self.get("advanced-purchase/stock", {"TaskID": task_id})

    def product_availability(self, location: str | None = None, sku: str | None = None) -> Iterator[dict]:
        return self.pages("ref/productavailability", "ProductAvailabilityList",
                          {"Location": location, "Sku": sku})


def _retry_after(headers: dict[str, str], default: float) -> float:
    v = (headers or {}).get("retry-after")
    try:
        return max(float(v), 1.0) if v is not None else default
    except ValueError:
        return default


def _snippet(body: bytes) -> str:
    return (body or b"")[:200].decode("utf-8", "replace").replace("\n", " ")
