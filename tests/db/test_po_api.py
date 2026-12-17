"""The PO API handler end to end on a real Postgres: create PO-1042, read it back."""
import json

import pytest

from tests.conftest import load_json

pytest.importorskip("psycopg")


@pytest.fixture()
def api(db, monkeypatch):
    import lambdas.po_api.handler as h
    monkeypatch.setattr(h, "_db", db)
    return h.handler


def post(api, body):
    r = api({"routeKey": "POST /purchase-orders", "body": json.dumps(body)})
    return r["statusCode"], json.loads(r["body"])


def get(api, number):
    r = api({"routeKey": "GET /purchase-orders/{poNumber}", "pathParameters": {"poNumber": number}})
    return r["statusCode"], json.loads(r["body"])


def test_po_1042_round_trips(api):
    code, created = post(api, load_json("example/po_1042.json"))
    assert code == 201, created
    assert created["total"] == "13840.00"
    assert [i["amount"] for i in created["instalments"]] == ["4152.00", "9688.00"]
    assert created["on_books_at"] == "loaded_on_board"
    assert created["warnings"][0].startswith("container_on_sea_term")

    code, read = get(api, "PO-1042")
    assert code == 200
    created.pop("warnings")
    assert read == created


def test_po_1043_in_yuan_round_trips(api):
    assert post(api, load_json("example/po_1043.json"))[0] == 201
    code, read = get(api, "PO-1043")
    assert (code, read["currency"], read["total"]) == (200, "CNY", "44300.00")


def test_same_po_number_twice_is_a_conflict(api):
    post(api, load_json("example/po_1042.json"))
    code, body = post(api, load_json("example/po_1042.json"))
    assert code == 409 and "already exists" in body["errors"][0]


def test_invalid_po_is_rejected_before_the_database(api):
    raw = load_json("example/po_1042.json")
    raw["named_place"] = ""
    code, body = post(api, raw)
    assert code == 400 and any("no_named_place" in e for e in body["errors"])


def test_unknown_supplier_item_is_unprocessable_and_nothing_is_stored(api, db):
    raw = load_json("example/po_1042.json")
    raw["lines"][1]["supplier_item_code"] = "LY-NEW-9999"
    code, body = post(api, raw)
    assert code == 422 and "LY-NEW-9999" in body["errors"][0]
    assert db.execute("SELECT count(*) AS n FROM purchasing.purchase_order")[0]["n"] == 0


def test_missing_po_is_404(api):
    assert get(api, "PO-0000")[0] == 404


def test_body_that_is_not_json_is_400(api):
    r = api({"routeKey": "POST /purchase-orders", "body": "{"})
    assert r["statusCode"] == 400
