"""Day 8: the USITC HTS client against the real schedule (PLAN.md: a marked slow test).

The recorded replies in tests/fixtures/usitc/ were hand-written in the export shape because
hts.usitc.gov could not be reached from the build environment. This test is the check that the
field names and the rate inheritance hold against the live API. Rates change; the assertions
are about shape and inheritance, not about a particular rate.
"""
import os
import re

import pytest

from integrations.usitc.client import HtsClient

LIVE = pytest.mark.skipif(os.environ.get("USITC_LIVE") != "1", reason="set USITC_LIVE=1 to call the real API")


@pytest.mark.slow
@LIVE
def test_live_statistical_lines_carry_a_rate_from_their_8_digit_line():
    client = HtsClient()
    for number in ("9403.60.8081", "9405.21.6000", "6301.90.0030"):
        ln = client.line(number)
        assert ln.htsno == number
        assert ln.general and (ln.general == "Free" or re.search(r"\d", ln.general))
        assert re.sub(r"\D", "", number).startswith(re.sub(r"\D", "", ln.rate_from))


@pytest.mark.slow
@LIVE
def test_live_search_finds_a_heading():
    found = HtsClient().search("9403.60.80")
    assert any(a.htsno.startswith("9403.60.80") for a in found)
