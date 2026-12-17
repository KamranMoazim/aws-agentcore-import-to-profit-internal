"""Day 18: the Frankfurter client against recorded exchanges built from the v2 API schema."""
import os
from datetime import date
from decimal import Decimal

import pytest

from integrations.frankfurter.client import BASE_URL, FrankfurterClient, FrankfurterError, Response
from tests.conftest import load_json
from tests.support.fx import example_rates, recorded
from tests.support.replay import ReplayTransport


class Fixed:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def send(self, method, url, headers):
        return Response(self.status, {}, self.body.encode())


def test_one_call_asks_for_ecb_usd_cny_with_providers_expanded():
    client, t = recorded("rates_2026-10-17_2026-10-24.json")
    client.rates(date(2026, 10, 17), date(2026, 10, 24))
    assert t.done
    assert t.sent[0]["query"] == {"from": "2026-10-17", "to": "2026-10-24", "base": "USD", "quotes": "CNY",
                                  "providers": "ECB", "expand": "providers"}
    assert t.sent[0]["headers"]["User-Agent"].startswith("truemargin-fx/")


def test_weekend_carry_forward_and_the_identity_record_are_dropped():
    client, _ = recorded("rates_2026-10-17_2026-10-24.json")
    got = client.rates(date(2026, 10, 17), date(2026, 10, 24))
    assert [r.rate_date for r in got] == [date(2026, 10, d) for d in (19, 20, 21, 22, 23)]
    assert all(r.base == "USD" and r.quote == "CNY" and r.provider == "ECB" for r in got)
    assert got[-1].rate == Decimal("7.16") and isinstance(got[-1].rate, Decimal)


def test_rate_on_a_saturday_is_fridays():
    client, _ = recorded("rates_2026-10-17_2026-10-24.json")
    r = client.rate_on(date(2026, 10, 24))
    assert (r.rate_date, r.rate) == (date(2026, 10, 23), Decimal("7.16"))


def test_the_example_rates():
    by = {r.rate_date: r.rate for r in example_rates()}
    assert by[date(2026, 10, 30)] == Decimal("7.122")
    assert by[date(2026, 11, 30)] == Decimal("7.149")
    assert by[date(2026, 12, 8)] == Decimal("7.118")


def test_rate_limited_is_an_error_not_an_empty_list():
    client = FrankfurterClient(ReplayTransport(load_json("frankfurter/rate_limited.json"), BASE_URL))
    with pytest.raises(FrankfurterError, match="429"):
        client.rates(date(2026, 12, 10), date(2026, 12, 17))


def test_bad_answers_are_errors():
    with pytest.raises(FrankfurterError, match="500"):
        FrankfurterClient(Fixed(500, "oops")).rates(date(2026, 1, 1), date(2026, 1, 2))
    with pytest.raises(FrankfurterError, match="JSON"):
        FrankfurterClient(Fixed(200, "<html>")).rates(date(2026, 1, 1), date(2026, 1, 2))
    with pytest.raises(FrankfurterError, match="array"):
        FrankfurterClient(Fixed(200, '{"rates": {}}')).rates(date(2026, 1, 1), date(2026, 1, 2))
    with pytest.raises(FrankfurterError, match="after"):
        FrankfurterClient(Fixed(200, "[]")).rates(date(2026, 1, 2), date(2026, 1, 1))
    with pytest.raises(FrankfurterError, match="no ECB"):
        FrankfurterClient(Fixed(200, "[]")).rate_on(date(2026, 1, 2))
    with pytest.raises(FrankfurterError, match="https"):
        FrankfurterClient(Fixed(200, "[]"), base_url="http://api.frankfurter.dev/v2/")


def test_two_values_for_one_ecb_day_are_refused():
    body = ('[{"date":"2026-10-23","base":"USD","quote":"CNY","rate":7.16,'
            '"providers":[{"key":"ECB","date":"2026-10-23","rate":7.16}]},'
            '{"date":"2026-10-24","base":"USD","quote":"CNY","rate":7.17,'
            '"providers":[{"key":"ECB","date":"2026-10-23","rate":7.17}]}]')
    with pytest.raises(FrankfurterError, match="two different"):
        FrankfurterClient(Fixed(200, body)).rates(date(2026, 10, 23), date(2026, 10, 24))


@pytest.mark.slow
@pytest.mark.skipif(os.environ.get("FRANKFURTER_LIVE") != "1", reason="set FRANKFURTER_LIVE=1 to call the real API")
def test_live_frankfurter_answers_a_week_of_ecb_rates():
    got = FrankfurterClient().rates(date(2025, 3, 3), date(2025, 3, 9))
    assert len(got) == 5 and all(Decimal("5") < r.rate < Decimal("9") for r in got)
