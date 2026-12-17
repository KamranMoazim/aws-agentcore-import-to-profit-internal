"""The Mercury client against recorded responses (written from the API reference, not captured
live: see tests/fixtures/mercury/README.md)."""
import json
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from integrations.mercury import SANDBOX, MercuryClient, MercuryError, MercuryTimeout
from integrations.mercury.client import dumps, loads, note_marker
from tests.support.mercury_fake import ACCOUNT, KEYSTONE, REQUEST, TOKEN, FakeBank, RecordedTransport, fixture

KEY = "truemargin:PR-2026-11-02:BILL/KEYSTONE/KCB264471"
POST = r"/api/v1/account/[0-9a-f-]+/request-send-money"
GET_ONE = r"/api/v1/request-send-money/[0-9a-f-]+"
LIST = r"/api/v1/request-send-money"


def client(routes):
    t = RecordedTransport(routes)
    return MercuryClient(TOKEN, transport=t), t


def keystone_request(c):
    return c.request_send_money(ACCOUNT, recipient_id=KEYSTONE, amount=Decimal("510.00"), idempotency_key=KEY,
                                note="ISF filing and continuous bond, SHP-1042",
                                external_memo="Oakline Home Co. ISF filing and continuous bond, SHP-1042")


def test_request_send_money_sends_the_documented_body_to_the_documented_path():
    c, t = client({("POST", POST): "request_send_money.keystone.200.json"})
    resp = keystone_request(c)
    call = t.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{SANDBOX}/account/{ACCOUNT}/request-send-money"
    assert loads(call["body"]) == fixture("request_send_money.keystone.request.json")
    assert resp["status"] == "pendingApproval" and resp["requestId"] == REQUEST


def test_amount_goes_out_as_exact_decimal_text_never_a_float():
    c, t = client({("POST", POST): "request_send_money.keystone.200.json"})
    keystone_request(c)
    assert b'"amount":510.00' in t.calls[0]["body"]
    assert isinstance(fixture("request_send_money.keystone.200.json")["amount"], Decimal)
    with pytest.raises(TypeError):
        c.request_send_money(ACCOUNT, recipient_id=KEYSTONE, amount=510.0, idempotency_key=KEY)
    with pytest.raises(TypeError):
        dumps({"amount": 510.0})


@given(st.integers(min_value=1, max_value=10**11))
def test_any_amount_survives_the_round_trip_to_the_cent(cents):
    amount = Decimal(cents).scaleb(-2)
    assert loads(dumps({"amount": amount}))["amount"] == amount


@pytest.mark.parametrize("bad", [Decimal("0.00"), Decimal("0.001"), Decimal("-5.00"), Decimal("12.345")])
def test_refuses_amounts_the_bank_would_refuse(bad):
    c, t = client({})
    with pytest.raises(ValueError):
        c.request_send_money(ACCOUNT, recipient_id=KEYSTONE, amount=bad, idempotency_key=KEY)
    assert t.calls == []


def test_every_request_needs_an_idempotency_key_and_carries_its_marker_in_the_note():
    c, t = client({("POST", POST): "request_send_money.keystone.200.json"})
    with pytest.raises(ValueError, match="idempotency"):
        c.request_send_money(ACCOUNT, recipient_id=KEYSTONE, amount=Decimal("1.00"), idempotency_key="")
    keystone_request(c)
    body = loads(t.calls[0]["body"])
    assert body["idempotencyKey"] == KEY and note_marker(KEY) in body["note"]


def test_wires_are_not_sent_through_the_client():
    c, _ = client({})
    with pytest.raises(ValueError, match="instructions"):
        c.request_send_money(ACCOUNT, recipient_id=KEYSTONE, amount=Decimal("100.00"), idempotency_key=KEY,
                             payment_method="internationalWire")


def test_bearer_token_with_the_secret_token_prefix():
    c, t = client({("GET", GET_ONE): "get_request.pending.json"})
    c.get_send_money_request(REQUEST)
    assert t.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    bare = MercuryClient("abc123", transport=RecordedTransport({("GET", GET_ONE): "get_request.pending.json"}))
    bare.get_send_money_request(REQUEST)
    assert bare.transport.calls[0]["headers"]["Authorization"] == "Bearer secret-token:abc123"


@pytest.mark.parametrize("url", ["http://api-sandbox.mercury.com/api/v1", "https://api.mercury.com.evil.test/api/v1",
                                 "https://example.com/api/v1"])
def test_only_mercury_hosts_over_https(url):
    with pytest.raises(ValueError):
        MercuryClient(TOKEN, base_url=url)


@pytest.mark.parametrize("name,status", [("get_request.pending.json", "pendingApproval"),
                                         ("get_request.approved.json", "approved"),
                                         ("get_request.rejected.json", "rejected")])
def test_reads_each_documented_status(name, status):
    c, t = client({("GET", GET_ONE): name})
    r = c.get_send_money_request(REQUEST)
    assert r["status"] == status and t.calls[0]["path"] == f"/api/v1/request-send-money/{REQUEST}"
    if status != "pendingApproval":
        assert r["reviews"][0]["status"] == status


def test_ids_must_be_uuids_so_a_path_cannot_be_smuggled():
    c, t = client({})
    with pytest.raises(ValueError):
        c.get_send_money_request("../account/x")
    with pytest.raises(ValueError):
        c.get_recipient("abc")
    assert t.calls == []


def test_errors_raise_with_status_and_message():
    c, _ = client({("POST", POST): (400, "error.400.json"), ("GET", GET_ONE): (404, "error.404.json")})
    with pytest.raises(MercuryError) as e:
        keystone_request(c)
    assert e.value.status == 400 and "0.01" in e.value.message
    with pytest.raises(MercuryError) as e:
        c.get_send_money_request(REQUEST)
    assert e.value.status == 404


def test_list_pages_with_start_after_and_finds_our_request_by_marker():
    c, t = client({("GET", LIST): ["list_requests.page1.json", "list_requests.page2.json"]})
    found = c.find_request(ACCOUNT, KEY)
    assert found["requestId"] == REQUEST
    assert t.calls[0]["query"] == {"accountId": [ACCOUNT]}
    assert t.calls[1]["query"]["start_after"] == ["0d3e5f71-9a2b-4c8d-b6e4-1f0a9b8c7d65"]


def test_timeout_then_found_does_not_ask_the_bank_twice():
    c, t = client({("POST", POST): [MercuryTimeout("read timed out")],
                   ("GET", LIST): ["list_requests.page1.json", "list_requests.page2.json"]})
    resp, how = c.submit_once(ACCOUNT, recipient_id=KEYSTONE, amount=Decimal("510.00"), idempotency_key=KEY,
                              note="ISF filing and continuous bond, SHP-1042")
    assert how == "found_after_timeout" and resp["requestId"] == REQUEST
    assert [x["method"] for x in t.calls] == ["POST", "GET", "GET"]


def test_timeout_then_not_found_retries_once_with_the_same_key():
    c, t = client({("POST", POST): [MercuryTimeout("connect timed out"), "request_send_money.keystone.200.json"],
                   ("GET", LIST): ["list_requests.empty.json"]})
    resp, how = c.submit_once(ACCOUNT, recipient_id=KEYSTONE, amount=Decimal("510.00"), idempotency_key=KEY)
    assert how == "retried" and resp["status"] == "pendingApproval"
    posts = [loads(x["body"]) for x in t.calls if x["method"] == "POST"]
    assert len(posts) == 2 and posts[0] == posts[1]


def test_a_bank_that_remembers_keys_returns_one_request_for_the_same_key():
    bank = FakeBank()
    c, acct = bank.client()
    first = c.request_send_money(acct, recipient_id=KEYSTONE, amount=Decimal("510.00"), idempotency_key=KEY)
    again = c.request_send_money(acct, recipient_id=KEYSTONE, amount=Decimal("510.00"), idempotency_key=KEY)
    assert first["requestId"] == again["requestId"] and len(bank.requests) == 1


def test_recipient_fixture_has_the_documented_routing_fields():
    c, _ = client({("GET", r"/api/v1/recipient/[0-9a-f-]+"): "recipient.keystone.json"})
    r = c.get_recipient(KEYSTONE)
    assert r["status"] == "active" and r["defaultPaymentMethod"] == "ach"
    assert set(r["electronicRoutingInfo"]) >= {"accountNumber", "routingNumber", "electronicAccountType"}


def test_fixture_readme_says_they_were_not_captured_live():
    from tests.support.mercury_fake import FIX
    text = (FIX / "README.md").read_text()
    assert "not captured from a live" in text.replace("\n", " ")
    for f in FIX.glob("*.json"):
        json.loads(f.read_text())
