"""The example's ECB USD/CNY rates, read through the Frankfurter client from its recordings."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from integrations.frankfurter.client import BASE_URL, FrankfurterClient, Rate
from tests.conftest import load_json
from tests.support.replay import ReplayTransport

RECORDINGS = ("rates_2026-10-17_2026-10-24.json", "rates_2026-10-24_2026-10-31.json",
              "rates_2026-11-23_2026-11-30.json", "rates_2026-12-01_2026-12-08.json")


def recorded(name: str) -> tuple[FrankfurterClient, ReplayTransport]:
    t = ReplayTransport(load_json(f"frankfurter/{name}"), BASE_URL)
    return FrankfurterClient(t), t


def example_rates() -> list[Rate]:
    out: list[Rate] = []
    for name in RECORDINGS:
        client, _ = recorded(name)
        ex = load_json(f"frankfurter/{name}")["exchanges"][0]["request"]["query"]
        out += client.rates(date.fromisoformat(ex["from"]), date.fromisoformat(ex["to"]))
    return out


def rates_by_currency() -> dict[str, dict[date, Decimal]]:
    by: dict[str, dict[date, Decimal]] = {}
    for r in example_rates():
        by.setdefault(r.quote, {})[r.rate_date] = r.rate
    return by
