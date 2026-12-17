"""Cin7 Core stock on hand for the nightly reconciliation (day 15).

One GET ref/productavailability series per location Oakline rents at the 3PL. Harborview runs
one Cin7 account for all its clients, so the call is always filtered by location: an unfiltered
call would return every client's stock. Rows come back per SKU, location and bin; the bin is
where damage is kept apart (QUARANTINE).

The snapshot is hashed on its content, so a retried run that reads the same stock stores it once.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from integrations.cin7.client import Cin7Client
from integrations.cin7.receipts import stock_level
from truemargin.inventory.stock import StockLevel

LOCATIONS = ("Harborview 3PL - Newark", "Harborview 3PL - Elizabeth overflow")
WAREHOUSE_TZ = ZoneInfo("America/New_York")
DAY_ENDS = time(6, 0)            # a count taken before 06:00 belongs to the previous business day


def snapshot(client: Cin7Client, locations: tuple[str, ...] | list[str] = LOCATIONS) -> list[StockLevel]:
    out: list[StockLevel] = []
    for loc in locations:
        for row in client.product_availability(location=loc):
            level = stock_level(row)
            if level.location != loc:
                raise ValueError(f"asked Cin7 for {loc!r}, got a row for {level.location!r}")
            if not level.sku:
                raise ValueError(f"a stock row in {loc!r} has no SKU")
            out.append(level)
    return sorted(out, key=lambda s: (s.sku, s.location, s.bin))


def content_hash(levels: list[StockLevel]) -> str:
    rows = sorted((asdict(s) for s in levels), key=lambda r: (r["sku"], r["location"], r["bin"]))
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def business_date(taken_at: datetime) -> date:
    """The warehouse day a count describes: New York time, and before 06:00 still yesterday."""
    if taken_at.tzinfo is None:
        taken_at = taken_at.replace(tzinfo=timezone.utc)
    local = taken_at.astimezone(WAREHOUSE_TZ)
    return local.date() - timedelta(days=1) if local.time() < DAY_ENDS else local.date()
