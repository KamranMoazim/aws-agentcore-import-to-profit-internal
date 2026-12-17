"""Day 11: the Cin7 Core client against recorded responses (no account, no network)."""
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from integrations.cin7 import client as c7
from integrations.cin7.client import AuthFailed, Cin7Client, Cin7Error, Credentials, RateLimited, Response
from tests.conftest import load_json
from tests.support.replay import ReplayTransport

CREDS = Credentials("acct-0f3c9a", "k3y-that-must-never-be-logged")
HEADERS = ("api-auth-accountid", "api-auth-applicationkey")


class FakeTime:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class Scripted:
    """Answers every request with the next scripted response."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.urls: list[str] = []
        self.headers: list[dict] = []

    def send(self, method, url, headers):
        self.urls.append(url)
        self.headers.append(headers)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return r


def ok(body):
    return Response(200, {}, json.dumps(body).encode())


def client(transport, **kw):
    t = FakeTime()
    return Cin7Client(CREDS, transport, clock=t.clock, sleep=t.sleep, **kw), t


# ---- the documented shape ---------------------------------------------------------------------

def test_base_url_and_header_auth():
    tr = Scripted(ok({"ID": "x"}))
    cl, _ = client(tr)
    cl.advanced_purchase("7c1e4b52-1042-4f0a-9d3e-5b8a2c6e1042")
    assert tr.urls == ["https://inventory.dearsystems.com/ExternalApi/v2/advanced-purchase"
                       "?ID=7c1e4b52-1042-4f0a-9d3e-5b8a2c6e1042"]
    assert tr.headers[0]["api-auth-accountid"] == "acct-0f3c9a"
    assert tr.headers[0]["api-auth-applicationkey"] == "k3y-that-must-never-be-logged"


def test_only_https():
    with pytest.raises(ValueError):
        Cin7Client(CREDS, Scripted(ok({})), base_url="http://inventory.dearsystems.com/ExternalApi/v2/")


def test_updated_since_is_sent_to_the_second_in_utc():
    tr = Scripted(ok({"Total": 0, "Page": 1, "PurchaseList": []}))
    cl, _ = client(tr)
    assert list(cl.purchase_list(datetime(2026, 11, 24, 21, 45, tzinfo=timezone.utc))) == []
    assert tr.urls[0].endswith("purchaseList?Page=1&Limit=100&UpdatedSince=2026-11-24T21%3A45%3A00")


def test_stock_on_hand_pages_until_total():
    rec = load_json("cin7/stock_on_hand_2026-11-25.json")
    tr = ReplayTransport(rec, c7.BASE_URL, required_headers=HEADERS)
    cl, _ = client(tr, page_size=3)
    rows = list(cl.product_availability(location="Harborview 3PL - Newark"))
    assert [r["SKU"] for r in rows] == ["OAK-SIDE-NAT", "OAK-SIDE-NAT", "LAMP-CER-SAGE", "THROW-LIN-130",
                                        "THROW-LIN-150"]
    assert tr.done and cl.calls == 2


def test_numbers_come_back_as_decimal_never_float():
    rec = load_json("cin7/poll_2026-11-24.json")
    body = rec["exchanges"][1]["response"]["body"]
    tr = Scripted(ok(body))
    cl, _ = client(tr)
    doc = cl.advanced_purchase(body["ID"])
    line = doc["StockReceived"][0]["Lines"][0]
    assert isinstance(line["Quantity"], Decimal) and line["Quantity"] == 237
    assert isinstance(doc["Order"]["Lines"][0]["Price"], Decimal)        # the 3PL keys no prices: 0.0


def test_an_empty_page_ends_paging_even_if_total_says_more():
    tr = Scripted(ok({"Total": 50, "Page": 1, "PurchaseList": [{"ID": "a"}]}),
                  ok({"Total": 50, "Page": 2, "PurchaseList": []}))
    cl, _ = client(tr)
    assert [r["ID"] for r in cl.purchase_list()] == ["a"]
    assert len(tr.urls) == 2


# ---- 60 calls a minute ------------------------------------------------------------------------

def test_a_429_waits_for_the_window_and_retries():
    rec = load_json("cin7/poll_2026-11-25.json")
    tr = ReplayTransport({"exchanges": rec["exchanges"][:2]}, c7.BASE_URL, required_headers=HEADERS)
    cl, t = client(tr)
    rows = list(cl.purchase_list(datetime(2026, 11, 24, 21, 45, tzinfo=timezone.utc)))
    assert [r["OrderNumber"] for r in rows] == ["PO-1042", "PO-1043"]
    assert t.slept == [60.0] and cl.calls == 2 and tr.done


def test_retry_after_is_honoured_when_sent():
    tr = Scripted(Response(429, {"retry-after": "7"}, b""), ok({"ID": "x"}))
    cl, t = client(tr)
    cl.advanced_purchase("x")
    assert t.slept == [7.0]


def test_rate_limited_for_good_raises():
    tr = Scripted(Response(429, {}, b"limit"))
    cl, t = client(tr, max_retries=2)
    with pytest.raises(RateLimited):
        cl.advanced_purchase("x")
    assert len(tr.urls) == 3 and t.slept == [60.0, 60.0]


def test_the_client_never_sends_the_61st_call_inside_a_minute():
    tr = Scripted(ok({"ID": "x"}))
    cl, t = client(tr)
    for _ in range(60):
        cl.advanced_purchase("x")
        t.t += 0.5                     # 60 calls in 30 seconds
    assert t.slept == []
    cl.advanced_purchase("x")          # the 61st waits until the first call is a minute old
    assert t.slept == [pytest.approx(30.0)]
    assert len(tr.urls) == 61


def test_server_errors_back_off_then_give_up():
    tr = Scripted(Response(503, {}, b""), Response(502, {}, b""), ok({"ID": "x"}))
    cl, t = client(tr)
    assert cl.advanced_purchase("x") == {"ID": "x"}
    assert t.slept == [1, 2]
    tr = Scripted(Response(500, {}, b"boom"))
    cl, t = client(tr, max_retries=1)
    with pytest.raises(Cin7Error, match="HTTP 500"):
        cl.advanced_purchase("x")


# ---- the key stays secret ------------------------------------------------------------------------

def test_bad_credentials_fail_without_echoing_the_key(caplog):
    tr = Scripted(Response(403, {}, b"Incorrect credentials!"))
    cl, _ = client(tr)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(AuthFailed) as e:
        cl.advanced_purchase("x")
    assert CREDS.application_key not in str(e.value)
    assert CREDS.application_key not in caplog.text
    assert CREDS.application_key not in repr(cl) and CREDS.application_key not in repr(CREDS)


def test_other_client_errors_show_a_snippet_of_the_body():
    cl, _ = client(Scripted(Response(400, {}, b'[{"ErrorCode": 400, "Exception": "Page must be > 0"}]')))
    with pytest.raises(Cin7Error, match="Page must be > 0"):
        cl.advanced_purchase("x")


def test_credentials_from_the_secret():
    good = Credentials.from_secret_string('{"account_id": "acct-1", "application_key": "abc"}')
    assert good.configured and good.account_id == "acct-1"
    placeholder = Credentials.from_secret_string('{"account_id": "REPLACE_ME", "application_key": "gen"}')
    assert not placeholder.configured
    with pytest.raises(Cin7Error) as e:
        Credentials.from_secret_string('{"application_key": "s3cr3t-value"}')
    assert "s3cr3t-value" not in str(e.value)
    with pytest.raises(Cin7Error):
        Credentials.from_secret_string("not json s3cr3t")


# ---- scripts/live_cin7.py (not run against Cin7 here) -------------------------------------------------

def _live_script():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "scripts" / "live_cin7.py"
    spec = importlib.util.spec_from_file_location("live_cin7", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_live_script_needs_credentials(monkeypatch, capsys):
    monkeypatch.delenv("CIN7_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CIN7_APPLICATION_KEY", raising=False)
    assert _live_script().main([]) == 2
    assert "CIN7_ACCOUNT_ID" in capsys.readouterr().err


def test_live_recordings_keep_no_credentials():
    mod = _live_script()
    rec = mod.Recorder(Scripted(Response(200, {"api-auth-applicationkey": "echoed?"}, b'{"Total": 0}')))
    cl = Cin7Client(CREDS, rec, sleep=lambda s: None)
    list(cl.purchase_list())
    text = json.dumps(rec.exchanges)
    assert CREDS.application_key not in text and "echoed?" not in text
    assert rec.exchanges[0]["request"] == {"method": "GET", "path": "purchaseList",
                                           "query": {"Page": "1", "Limit": "100"}}
