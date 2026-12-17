"""The running example's December sales (day 19): the SHP-1042 cost layers and the Shopify
webhooks from tests/fixtures/shopify/december_events.json."""
from datetime import date
from decimal import Decimal

from tests.conftest import load_json
from truemargin import margin
from truemargin.margin import usd


def layers() -> list[margin.Layer]:
    raw = next(e for e in load_json("ledger/shp_1042_events.json")["events"] if e["detail-type"] == "Goods Received")
    d = raw["detail"]
    return [margin.Layer(d["shipment_ref"], ly["sku"], date.fromisoformat(d["received_on"]), ly["units"],
                         margin.Money.of(ly["landed"], "USD"), Decimal(ly["volume"]), margin.Money.of(ly["value"], "USD"))
            for ly in d["layers"]]


def december() -> list[dict]:
    return load_json("shopify/december_events.json")["events"]


def pools() -> dict[str, margin.Pool]:
    return {ly.sku: margin.Pool(ly.sku, ly.units, ly.landed) for ly in layers()}


FREIGHT_VARIANCE = usd(28500)        # BWF-INV-26-4471: 4,485.00 billed against 4,200.00 accrued
