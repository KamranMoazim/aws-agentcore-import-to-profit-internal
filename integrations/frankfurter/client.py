"""Frankfurter API v2, the one call TrueMargin needs: ECB reference rates for a date range.

    base      https://api.frankfurter.dev/v2/
    auth      none (public, rate limited against abuse)
    GET rates?from=YYYY-MM-DD&to=YYYY-MM-DD&base=USD&quotes=CNY&providers=ECB&expand=providers

The reply is a JSON array, one record per date and currency pair, plus an identity record
(base = quote, rate 1). With `expand=providers`, each record lists the provider observations
it came from; the ECB entry's `date` is the day the ECB actually published. The ECB publishes
on TARGET working days only, so a Saturday has no rate of its own: we keep the observation
date, never the date that was asked for.

Rates are quoted the way the ledger wants them: with base USD, `rate` is yuan per dollar.
JSON numbers are parsed as Decimal, so 7.1600 never passes through a float.

These are reference rates. The bank's rate on the day of a payment is what goes on the
payment; the ECB rate books invoices and revalues what is still owed at month end.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Protocol

BASE_URL = "https://api.frankfurter.dev/v2/"
PROVIDER = "ECB"
USER_AGENT = "truemargin-fx/1.0"
LOOKBACK_DAYS = 7          # a holiday week still has a rate inside it


class FrankfurterError(Exception):
    pass


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


class Transport(Protocol):
    def send(self, method: str, url: str, headers: dict[str, str]) -> Response: ...


class UrllibTransport:
    def __init__(self, timeout_s: float = 15.0):
        self.timeout_s = timeout_s

    def send(self, method: str, url: str, headers: dict[str, str]) -> Response:
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:  # noqa: S310 (https base only)
                return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, {k.lower(): v for k, v in e.headers.items()}, e.read())


@dataclass(frozen=True)
class Rate:
    """One published rate: `rate` units of `quote` per 1 `base`, as published on `rate_date`."""
    rate_date: date
    base: str
    quote: str
    rate: Decimal
    provider: str = PROVIDER


class FrankfurterClient:
    def __init__(self, transport: Transport | None = None, *, base_url: str = BASE_URL):
        if not base_url.startswith("https://"):
            raise FrankfurterError("the Frankfurter base URL must be https")
        self.transport = transport or UrllibTransport()
        self.base_url = base_url

    def get(self, path: str, params: dict[str, str]):
        url = self.base_url + path + "?" + urllib.parse.urlencode(params)
        res = self.transport.send("GET", url, {"Accept": "application/json", "User-Agent": USER_AGENT})
        if res.status == 429:
            raise FrankfurterError("rate limited by Frankfurter (429); the next scheduled run fills the gap")
        if res.status >= 400:
            raise FrankfurterError(f"Frankfurter answered {res.status}: {res.body[:200].decode(errors='replace')}")
        try:
            return json.loads(res.body, parse_float=Decimal, parse_int=Decimal)
        except ValueError as e:
            raise FrankfurterError("Frankfurter sent a body that is not JSON") from e

    def rates(self, start: date, end: date, quote: str = "CNY", base: str = "USD") -> list[Rate]:
        """ECB rates published between start and end, one per publication day, oldest first."""
        if end < start:
            raise FrankfurterError(f"{start} is after {end}")
        data = self.get("rates", {"from": start.isoformat(), "to": end.isoformat(), "base": base,
                                  "quotes": quote, "providers": PROVIDER, "expand": "providers"})
        if not isinstance(data, list):
            raise FrankfurterError("expected a JSON array of rate records")
        out: dict[date, Rate] = {}
        for rec in data:
            if rec.get("base") != base or rec.get("quote") != quote:
                continue                                   # the identity record, or a pair we didn't ask for
            observed, value = _observation(rec)
            if not (start <= observed <= end) or value <= 0:
                continue                                   # carried forward from before the range
            prev = out.get(observed)
            if prev is not None and prev.rate != value:
                raise FrankfurterError(f"two different {base}/{quote} rates for {observed}: {prev.rate}, {value}")
            out[observed] = Rate(observed, base, quote, value)
        return [out[d] for d in sorted(out)]

    def rate_on(self, on: date, quote: str = "CNY", base: str = "USD") -> Rate:
        """The rate in force on a day: the last one published on or before it."""
        found = self.rates(on - timedelta(days=LOOKBACK_DAYS), on, quote, base)
        if not found:
            raise FrankfurterError(f"no ECB {base}/{quote} rate in the {LOOKBACK_DAYS} days to {on}")
        return found[-1]


def _observation(rec: dict) -> tuple[date, Decimal]:
    """The ECB's own publication date and rate when the record lists providers; the record's otherwise."""
    for p in rec.get("providers") or []:
        if p.get("key") == PROVIDER and not p.get("excluded"):
            return date.fromisoformat(p["date"]), Decimal(p["rate"])
    return date.fromisoformat(rec["date"]), Decimal(rec["rate"])
