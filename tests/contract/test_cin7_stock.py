"""Day 15: Cin7 Core stock on hand through the real client, against recorded responses."""
from datetime import datetime

import pytest

from integrations.cin7 import client as c7
from integrations.cin7 import stock as cin7_stock
from integrations.cin7.client import Cin7Client, Credentials
from tests.conftest import load_json
from tests.support.replay import ReplayTransport

HEADERS = ("api-auth-accountid", "api-auth-applicationkey")


def client(rec):
    tr = ReplayTransport(rec, c7.BASE_URL, required_headers=HEADERS)
    return Cin7Client(Credentials("acct", "key"), tr, sleep=lambda s: None, page_size=100), tr


@pytest.mark.parametrize("name", ["stock_on_hand_2026-11-26.json", "stock_on_hand_2026-11-27.json",
                                  "stock_on_hand_2026-11-28.json"])
def test_one_filtered_series_per_location_in_order(name):
    rec = load_json(f"cin7/{name}")
    cl, tr = client(rec)
    levels = cin7_stock.snapshot(cl)
    assert tr.done
    assert [s["query"]["Location"] for s in tr.sent] == list(cin7_stock.LOCATIONS)
    assert all(s["path"] == "ref/productavailability" for s in tr.sent)
    assert levels == sorted(levels, key=lambda s: (s.sku, s.location, s.bin))
    assert {s.location for s in levels} <= set(cin7_stock.LOCATIONS)


def test_the_night_of_the_28th_has_the_planted_problems():
    cl, _ = client(load_json("cin7/stock_on_hand_2026-11-28.json"))
    levels = cin7_stock.snapshot(cl)
    by = {(s.sku, s.location, s.bin): s.on_hand for s in levels}
    assert by[("THROW-LIN-130", "Harborview 3PL - Newark", "B-02")] == 398
    assert by[("OAK-SIDE-NAT", "Harborview 3PL - Elizabeth overflow", "E-11")] == 100
    assert by[("MIR-OAK-80", "Harborview 3PL - Newark", "SAMPLES")] == 2
    assert cin7_stock.business_date(datetime.fromisoformat(load_json("cin7/stock_on_hand_2026-11-28.json")["now"])) \
        .isoformat() == "2026-11-28"


def _one(rows):
    body = {"Total": len(rows), "Page": 1, "ProductAvailabilityList": rows}
    return {"exchanges": [{"request": {"method": "GET", "path": "ref/productavailability",
                                       "query": {"Location": "Harborview 3PL - Newark", "Page": "1", "Limit": "100"}},
                           "response": {"status": 200, "body": body}}]}


def test_a_row_for_another_location_is_refused():
    rec = _one([{"SKU": "OAK", "Location": "Harborview 3PL - Other client", "Bin": "A", "OnHand": 1}])
    cl, _ = client(rec)
    with pytest.raises(ValueError, match="asked Cin7 for"):
        cin7_stock.snapshot(cl, ["Harborview 3PL - Newark"])


def test_a_row_with_no_sku_is_refused():
    rec = _one([{"SKU": " ", "Location": "Harborview 3PL - Newark", "Bin": "A", "OnHand": 1}])
    cl, _ = client(rec)
    with pytest.raises(ValueError, match="no SKU"):
        cin7_stock.snapshot(cl, ["Harborview 3PL - Newark"])


def test_the_content_hash_ignores_order_and_sees_any_change():
    cl, _ = client(load_json("cin7/stock_on_hand_2026-11-28.json"))
    levels = cin7_stock.snapshot(cl)
    h = cin7_stock.content_hash(levels)
    assert h == cin7_stock.content_hash(list(reversed(levels)))
    from dataclasses import replace
    changed = [replace(levels[0], on_hand=levels[0].on_hand + 1)] + levels[1:]
    assert h != cin7_stock.content_hash(changed)
