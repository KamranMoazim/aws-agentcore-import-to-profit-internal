"""Terminal49 client, webhook signature and payload normalization, on recorded-shape fixtures."""
import base64
import json
from datetime import datetime

import pytest

from integrations.http import HttpError, Recorded, Response
from integrations.terminal49 import normalize, webhooks
from integrations.terminal49.client import Terminal49
from tests.conftest import FIXTURES, load_json

T49 = FIXTURES / "terminal49"
SECRET = "whsec-test-only"


def body(name: str) -> bytes:
    return (T49 / "webhooks" / name).read_bytes()


def fixture_route(method, url, headers, data):
    assert headers["Authorization"] == "Token test-key"
    if method == "POST" and url.endswith("/tracking_requests"):
        number = json.loads(data)["data"]["attributes"]["request_number"]
        kind = "mbl" if number.startswith("ONEY") else "hbl"
        return Response(201, (T49 / f"api/tracking_request_{kind}_pending.json").read_bytes())
    if "/transport_events" in url:
        page = 2 if "page%5Bnumber%5D=2" in url else 1
        return Response(200, (T49 / f"api/transport_events_page{page}.json").read_bytes())
    if "/shipments/" in url:
        return Response(200, (T49 / "api/shipment.json").read_bytes())
    if "/tracking_requests/" in url:
        return Response(200, (T49 / "api/tracking_request_hbl_failed.json").read_bytes())
    return Response(404, b'{"errors":[{"status":"404"}]}')


def test_tracking_request_body_and_auth():
    rec = Recorded(fixture_route)
    tr = Terminal49("test-key", rec).create_tracking_request(request_type="bill_of_lading",
                                                             request_number="ONEYSZXF07316500", scac="ONEY",
                                                             ref_numbers=["SHP-1042"])
    method, url, headers, data = rec.calls[0]
    assert (method, url) == ("POST", "https://api.terminal49.com/v2/tracking_requests")
    assert headers["Content-Type"] == "application/vnd.api+json"
    assert json.loads(data) == {"data": {"type": "tracking_request", "attributes": {
        "request_type": "bill_of_lading", "request_number": "ONEYSZXF07316500", "scac": "ONEY",
        "ref_numbers": ["SHP-1042"]}}}
    assert tr.status == "pending" and tr.shipment_id is None


def test_the_house_bill_comes_back_not_found():
    tr = Terminal49("test-key", Recorded(fixture_route)).get_tracking_request("x")
    assert (tr.status, tr.failed_reason, tr.request_number) == ("failed", "not_found", "BWFNYC2611087")


def test_transport_events_follow_the_next_link():
    rec = Recorded(fixture_route)
    events = Terminal49("test-key", rec).transport_events("c-1")
    assert len(events) == 14 and len(rec.calls) == 2
    number, e = normalize.transport_event(events[2])
    assert number == "ONEU7039187"
    assert (e.code, e.locode, e.vessel, e.voyage) == ("vessel_loaded", "CNYTN", "MERIDIAN HARMONY", "071E")
    assert e.occurred_at == datetime.fromisoformat("2026-11-03T14:20:00+08:00")


def test_errors_carry_the_status_and_say_whether_to_retry():
    t = Terminal49("test-key", Recorded(lambda *a: Response(429, b"slow down")))
    with pytest.raises(HttpError) as e:
        t.get_tracking_request("x")
    assert e.value.status == 429 and e.value.retryable
    with pytest.raises(ValueError):
        Terminal49("")


def test_signature_is_checked_on_the_raw_bytes():
    raw = body("04_vessel_departed.json")
    webhooks.verify(SECRET, raw, webhooks.sign(SECRET, raw))
    with pytest.raises(webhooks.BadSignature):
        webhooks.verify(SECRET, raw + b" ", webhooks.sign(SECRET, raw))
    with pytest.raises(webhooks.BadSignature):
        webhooks.verify(SECRET, raw, webhooks.sign("someone-else", raw))
    with pytest.raises(webhooks.BadSignature):
        webhooks.verify(SECRET, raw, None)
    with pytest.raises(webhooks.BadSignature, match="no webhook secret"):
        webhooks.verify("", raw, "abc")


def test_base64_bodies_from_api_gateway_are_decoded_before_the_check():
    raw = body("03_vessel_loaded.json")
    event = {"isBase64Encoded": True, "body": base64.b64encode(raw).decode(),
             "headers": {"X-T49-Webhook-Signature": webhooks.sign(SECRET, raw)}}
    assert webhooks.raw_body(event) == raw
    assert webhooks.header(event, webhooks.SIGNATURE_HEADER) == webhooks.sign(SECRET, raw)


def test_a_retry_is_the_same_notification():
    a, b = webhooks.parse(body("04_vessel_departed.json")), webhooks.parse(body("05_vessel_departed_retry.json"))
    assert a.id == b.id and a.reference_id == b.reference_id


def test_notifications_normalize_to_events_etas_and_last_free_days():
    seq = load_json("terminal49/webhooks/sequence.json")
    parts = normalize.from_notification(webhooks.parse(body("10_vessel_discharged.json")))
    [(number, e)] = parts["events"]
    assert number == "ONEU7039187" and e.code == "vessel_discharged" and e.locode == "USEWR"
    eta = normalize.from_notification(webhooks.parse(body(seq["eta_updates"][0])))["etas"][0]
    assert eta.bill_of_lading == "ONEYSZXF07316500" and eta.eta.isoformat() == "2026-11-30T08:00:00-05:00"
    lfd = normalize.from_notification(webhooks.parse(body(seq["lfd"])))["lfds"][0]
    assert (lfd.container_number, lfd.last_free_day.isoformat()) == ("ONEU7039187", "2026-12-08")
    tr = normalize.from_notification(webhooks.parse(body(seq["received_in_order"][0])))["tracking_request"]
    assert tr["attributes"]["status"] == "created"


def test_not_a_notification_is_refused():
    with pytest.raises(ValueError):
        webhooks.parse(json.dumps({"data": {"id": "1", "type": "shipment"}}).encode())
