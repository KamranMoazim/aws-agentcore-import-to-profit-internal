"""Day 8: rates by date, duty per line, MPF and HMF, the 7501 reader and the comparison."""
import copy
import json
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from integrations.http import HttpError, Recorded, Response
from integrations.usitc.client import HtsApiError, HtsClient, lines, parse
from tests.conftest import load_json
from tests.support.duty_book import S122, book
from truemargin import bda
from truemargin.duty import compare as cmp
from truemargin.duty import entry_summary as es
from truemargin.duty import fees
from truemargin.duty.estimate import EntryLine, estimate, to_usd
from truemargin.duty.rates import HtsRate, NoRate, NotAdValorem, RateBook, ad_valorem, normalize_htsno
from truemargin.money import Money

USD = "USD"
DEC2 = date(2026, 12, 2)
CNY = {"CNY": Decimal("7.16")}


def usd(s):
    return Money.of(s, USD)


def shp_1042_lines():
    return [
        EntryLine(1, "9403.60.8081", "Solid oak side table", "CN", usd("11640"), "OAK-SIDE-NAT", "PO-1042"),
        EntryLine(2, "9405.21.6000", "Ceramic table lamp", "CN", usd("2200"), "LAMP-CER-SAGE", "PO-1042"),
        EntryLine(3, "6301.90.0030", "Linen throw 130x170", "CN", Money.of("27200", "CNY"), "THROW-LIN-130", "PO-1043"),
        EntryLine(4, "6301.90.0030", "Linen throw 150x200", "CN", Money.of("17100", "CNY"), "THROW-LIN-150", "PO-1043"),
    ]


# ---- rates ---------------------------------------------------------------------------------

def test_rates_read_as_the_schedule_prints_them():
    assert ad_valorem("Free") == 0
    assert ad_valorem("25%") == 25
    assert ad_valorem("3.9 %") == Decimal("3.9")
    for compound in ("2.8¢/kg + 5%", "$1.50 each", ""):
        with pytest.raises(NotAdValorem):
            ad_valorem(compound)


def test_one_statistical_number_however_it_is_written():
    assert normalize_htsno("9403608081") == normalize_htsno("9403.60.80.81") == "9403.60.8081"
    with pytest.raises(ValueError):
        normalize_htsno("9403.60")


def test_the_rate_is_the_one_in_force_on_the_day_of_entry():
    b = RateBook([HtsRate("9405.21.6000", "3.9%", date(2026, 1, 1), date(2026, 6, 30)),
                  HtsRate("9405.21.6000", "6%", date(2026, 7, 1))])
    assert b.general("9405.21.6000", date(2026, 6, 30)).general == "3.9%"
    assert b.general("9405.21.6000", date(2026, 7, 1)).general == "6%"
    with pytest.raises(NoRate):
        b.general("9405.21.6000", date(2025, 12, 31))


def test_overlapping_rates_are_refused_rather_than_picked():
    b = RateBook([HtsRate("9405.21.6000", "3.9%", date(2026, 1, 1)), HtsRate("9405.21.6000", "6%", date(2026, 7, 1))])
    with pytest.raises(NoRate, match="overlap"):
        b.general("9405.21.6000", date(2026, 8, 1))


def test_section_301_stacks_on_goods_of_china_only():
    b = book()
    assert [(a.number, a.rate) for a in b.applied("9403.60.8081", "CN", DEC2)] == [
        ("9403.60.8081", "Free"), ("9903.88.03", "25%")]
    assert [a.number for a in b.applied("9403.60.8081", "VN", DEC2)] == ["9403.60.8081"]


def test_an_exclusion_takes_a_number_out_of_an_action():
    from tests.support.duty_book import S301_LIST3
    excluded = copy.copy(S301_LIST3)
    object.__setattr__(excluded, "excludes", ("9405.21.6000",))
    b = RateBook(book().rates, [excluded])
    assert [a.number for a in b.applied("9405.21.6000", "CN", DEC2)] == ["9405.21.6000"]


def test_section_122_applied_between_february_24_and_july_24_2026():
    b = book()
    assert "9903.03.01" not in [a.number for a in b.applied("9405.21.6000", "CN", date(2026, 2, 23))]
    assert "9903.03.01" in [a.number for a in b.applied("9405.21.6000", "CN", date(2026, 2, 24))]
    assert "9903.03.01" in [a.number for a in b.applied("9405.21.6000", "CN", date(2026, 7, 24))]
    assert "9903.03.01" not in [a.number for a in b.applied("9405.21.6000", "CN", date(2026, 7, 25))]
    assert b.changes_between("9405.21.6000", "CN", date(2026, 7, 10), date(2026, 8, 14)) == [date(2026, 7, 25)]
    assert S122.effective_to == date(2026, 7, 24)


# ---- fees ----------------------------------------------------------------------------------

def test_mpf_floor_and_cap_change_on_october_1():
    small, large = usd("5000"), usd("1000000")
    assert fees.mpf(small, date(2026, 9, 30)) == usd("33.58")
    assert fees.mpf(small, date(2026, 10, 1)) == usd("34.58")
    assert fees.mpf(large, date(2026, 9, 30)) == usd("651.50")
    assert fees.mpf(large, date(2026, 10, 1)) == usd("670.86")
    assert fees.mpf(usd("20027"), DEC2) == usd("69.37")


def test_a_fee_year_not_in_the_table_is_refused():
    with pytest.raises(fees.UnknownFeeYear, match="2028"):
        fees.mpf(usd("20000"), date(2027, 10, 1))


def test_hmf_is_on_ocean_cargo_only():
    assert fees.hmf(usd("20027")) == usd("25.03")
    assert fees.hmf(usd("20027"), ocean=False) == usd("0")


@given(st.integers(min_value=250_001, max_value=10**10))
def test_mpf_stays_between_floor_and_cap(minor):
    m = fees.mpf(Money(minor, USD), DEC2)
    assert usd("34.58") <= m <= usd("670.86")


# ---- the estimate --------------------------------------------------------------------------

def test_shp_1042_is_four_calculations_not_one_average():
    est = estimate(shp_1042_lines(), book=book(), entry_date=DEC2, fx=CNY)
    assert est.complete
    assert [(ln.htsno, str(ln.entered_value.as_decimal()), str(ln.duty.as_decimal())) for ln in est.lines] == [
        ("9403.60.8081", "11640.00", "2910.00"), ("9405.21.6000", "2200.00", "635.80"),
        ("6301.90.0030", "3799.00", "569.86"), ("6301.90.0030", "2388.00", "358.20")]
    assert est.entered_value == usd("20027")
    assert est.duty == usd("4473.86")
    assert (est.mpf, est.hmf, est.total) == (usd("69.37"), usd("25.03"), usd("4568.26"))
    blended = usd("4473.86").as_decimal() / usd("20027").as_decimal()
    assert abs(blended * 11640 - Decimal("2910.00")) > 300     # an average would misprice the tables


def test_entered_value_is_whole_dollars_at_the_quoted_rate():
    assert to_usd(Money.of("27200", "CNY"), CNY) == usd("3799")
    assert to_usd(usd("100.50"), {}) == usd("101")
    with pytest.raises(LookupError):
        to_usd(Money.of("1", "EUR"), CNY)


def test_what_cannot_be_priced_is_listed_not_guessed():
    lines = shp_1042_lines()
    lines[0] = EntryLine(1, "9403.60", "tables", "CN", usd("11640"))
    lines[1] = EntryLine(2, "9405.21.9999", "lamps", "CN", usd("2200"))
    est = estimate(lines, book=book(), entry_date=DEC2, fx={})
    assert [p.code for p in est.problems] == ["not_classified", "no_rate", "no_fx_rate", "no_fx_rate"]
    assert not est.complete and est.lines == []


def test_a_compound_rate_goes_to_a_person():
    b = RateBook([HtsRate("6301.90.0030", "2.8¢/kg + 5%", date(2026, 1, 1))])
    est = estimate([shp_1042_lines()[2]], book=b, entry_date=DEC2, fx=CNY)
    assert [p.code for p in est.problems] == ["not_ad_valorem"]


def test_an_informal_entry_is_flagged():
    est = estimate([EntryLine(1, "9405.21.6000", "lamps", "CN", usd("2000"))], book=book(), entry_date=DEC2)
    assert [p.code for p in est.problems] == ["informal_entry"]


def test_a_rate_change_between_departure_and_entry_is_on_the_estimate():
    ln = EntryLine(1, "9405.21.6000", "lamps", "CN", usd("22000"))
    est = estimate([ln], book=book(), entry_date=date(2026, 8, 14), since=date(2026, 7, 10))
    assert est.rate_changes == [{"lineNo": 1, "htsno": "9405.21.6000", "on": "2026-07-25"}]
    at_departure = estimate([ln], book=book(), entry_date=date(2026, 7, 10))
    assert at_departure.duty - est.duty == usd("2200.00")


# ---- the entry summary ---------------------------------------------------------------------

def form(**changes):
    result = load_json("bda/es_shp_1042.result.json")
    for path, value in changes.items():
        node = result["inference_result"]
        *head, leaf = path.split(".")
        for part in head:
            node = node[int(part)] if part.isdigit() else node[part]
        node[leaf] = value
    return es.from_extraction(bda.normalize(result))


def codes(p):
    return sorted(c.code for c in p.checks)


def test_blueprint_is_a_valid_bda_custom_schema():
    b = bda.load_blueprint("entry_summary")
    assert b["class"] and b["type"] == "object"
    assert set(b["properties"]) >= {"entry_number", "entry_date", "bl_number", "tariff_rows", "total_duty", "mpf",
                                    "hmf", "total"}
    row = b["definitions"]["TariffRow"]["properties"]
    assert all(v["inferenceType"] == "explicit" for v in row.values())


def test_the_brokers_form_reads_and_adds_up():
    p = form()
    assert p.ok, p.checks
    s = p.summary
    assert (s.entry_number, s.entry_date, s.summary_date, s.bl_number) == (
        "XYZ-0421042-6", DEC2, date(2026, 12, 4), "ONEYSZXF07316500")
    assert [(ln.line_no, ln.htsno, str(ln.entered_value.as_decimal())) for ln in s.lines] == [
        (1, "9403.60.8081", "11640.00"), (2, "9405.21.6000", "2200.00"), (3, "6301.90.0030", "6194.00")]
    assert [t.number for t in s.lines[0].tariffs] == ["9903.88.03", "9403.60.8081"]
    assert (s.duty, s.mpf, s.hmf, s.total) == (usd("4474.90"), usd("69.40"), usd("25.04"), usd("4569.34"))


def test_entry_numbers_are_filer_code_and_eight_digits():
    assert es.entry_number("xyz04210426") == "XYZ-0421042-6"
    assert es.entry_number("XYZ-0421042-6") == "XYZ-0421042-6"
    assert es.entry_number("0421042") is None
    assert "bad_entry_number" in codes(form(entry_number="ABC-12-3"))


def test_a_line_duty_that_is_not_its_rate_times_its_value():
    assert codes(form(**{"tariff_rows.5.duty": "464.50"})) == ["duty_total_mismatch", "line_duty_mismatch"]


def test_totals_that_do_not_add_up():
    assert codes(form(total="4569.43")) == ["total_mismatch"]
    assert codes(form(total_other="94.45")) == ["other_total_mismatch"]
    assert codes(form(total_entered_value="20043")) == ["value_total_mismatch"]
    assert codes(form(hmf="25.40", total_other="94.80", total="4569.70")) == ["hmf_mismatch"]


def test_a_line_needs_exactly_one_goods_number():
    p = form(**{"tariff_rows.1.hts_number": "9903.88.03"})
    assert "goods_number_count" in codes(p)
    assert not p.ok


def test_dates_are_the_forms_own_format():
    assert es.form_date("12/02/2026") == DEC2
    assert es.form_date("2026-12-02") == DEC2
    with pytest.raises(ValueError):
        es.form_date("2 Dec 2026")
    assert "missing_field" in codes(form(entry_date=""))


def test_another_entry_type_is_read_but_not_booked_automatically():
    assert codes(form(entry_type="11")) == ["not_a_consumption_entry"]


# ---- the comparison ------------------------------------------------------------------------

def test_shp_1042_differs_by_the_brokers_exchange_rate_and_the_fees_on_it():
    est = estimate(shp_1042_lines(), book=book(), entry_date=DEC2, fx=CNY)
    c = cmp.compare(est, form().summary)
    assert [(d.kind, d.htsno, str(d.amount.as_decimal())) for d in c.differences] == [
        ("value", "6301.90.0030", "1.04"), ("mpf", None, "0.03"), ("hmf", None, "0.01")]
    assert c.difference == usd("1.08") and not c.matches
    assert c.differences[0].key("XYZ-0421042-6") == "duty:XYZ-0421042-6:6301.90.0030:value"


def test_at_the_certified_rate_the_estimate_matches_the_entry():
    est = estimate(shp_1042_lines(), book=book(), entry_date=DEC2, fx={"CNY": Decimal("7.1520")})
    c = cmp.compare(est, form().summary)
    # per PO line the throws round to 3803 + 2391 = 6194, the broker's one line, but their duty
    # rounds per line to 929.12 against 929.10 on the total: cents of rounding, not a difference
    assert est.duty == usd("4474.92")
    assert c.matches and c.differences == [] and c.difference == usd("-0.02")


def test_a_number_the_broker_chose_differently_is_a_classification_difference():
    est = estimate(shp_1042_lines(), book=book(), entry_date=DEC2, fx={"CNY": Decimal("7.1520")})
    p = form(**{"tariff_rows.1.hts_number": "9403.60.8093"})
    c = cmp.compare(est, p.summary)
    assert sorted((d.kind, d.htsno) for d in c.differences) == [
        ("classification", "9403.60.8081"), ("classification", "9403.60.8093")]


def test_a_rate_the_estimate_did_not_apply():
    est = estimate(shp_1042_lines(), book=book(), entry_date=DEC2, fx={"CNY": Decimal("7.1520")})
    p = form(**{"tariff_rows.4.hts_number": "9903.88.03", "tariff_rows.4.rate": "25%",
                "tariff_rows.4.duty": "1548.50", "total_duty": "5558.85", "total": "5653.29"})
    assert p.ok, p.checks
    [d] = cmp.compare(est, p.summary).differences
    assert (d.kind, d.htsno, str(d.amount.as_decimal())) == ("rates", "6301.90.0030", "1083.93")


# ---- the HTS API ---------------------------------------------------------------------------

def usitc_route(method, url, headers, body):
    assert method == "GET" and url.startswith("https://hts.usitc.gov/reststop/exportList?")
    heading = url.split("from=")[1][:4]
    name = f"usitc/export_{heading}.json"
    try:
        return Response(200, json.dumps(load_json(name)["body"]).encode())
    except FileNotFoundError:
        return Response(404, b"[]")


def test_a_statistical_line_inherits_the_rate_of_its_8_digit_line():
    client = HtsClient(Recorded(usitc_route))
    ln = client.line("9403.60.8081")
    assert (ln.htsno, ln.general, ln.rate_from) == ("9403.60.8081", "Free", "9403.60.80")
    throws = client.line("6301900030")
    assert (throws.general, throws.rate_from, throws.chapter99) == ("7.5%", "6301.90.00", ("9903.88.15",))
    assert throws.description.endswith("Of flax (linen)")


def test_the_hts_client_asks_for_the_heading_only():
    rec = Recorded(usitc_route)
    HtsClient(rec).line("9405.21.6000")
    [(_, url, headers, _)] = rec.calls
    assert "from=9405&to=9405.99.9999&format=JSON&styles=false" in url
    assert headers["Accept"] == "application/json"


def test_replies_that_are_not_the_schedule_are_refused():
    with pytest.raises(HtsApiError):
        parse(load_json("usitc/not_hts.json")["body"])
    with pytest.raises(HtsApiError, match="not in the schedule"):
        HtsClient(Recorded(usitc_route)).line("9403.60.9999")
    with pytest.raises(HttpError):
        HtsClient(Recorded(usitc_route)).line("8471.30.0100")
    with pytest.raises(HtsApiError):
        HtsClient(base_url="http://hts.usitc.gov/reststop/")


def test_a_10_digit_line_with_no_rated_ancestor_is_skipped():
    arts = parse([{"htsno": "9999", "indent": "0", "description": "x", "general": ""},
                  {"htsno": "9999.00.0010", "indent": "1", "description": "y", "general": ""}])
    assert lines(arts) == []


# ---- the contract with the books (day 17) --------------------------------------------------

def test_the_entry_summary_event_posts_as_day_17_reads_it():
    from db.duty_repo import ENTRY_SUMMARY_FILED, EVENT_SOURCE, event_detail
    from tests.support.fx import rates_by_currency
    from truemargin.posting import Event, Journal
    raw = load_json("ledger/shp_1042_events.json")["events"]
    upto = next(i for i, e in enumerate(raw) if e["detail-type"] == ENTRY_SUMMARY_FILED)
    ours = {**raw[upto], "source": EVENT_SOURCE, "detail": event_detail(form().summary, "SHP-1042", "KCB")}
    j = Journal(rates=rates_by_currency())
    for e in raw[:upto] + [ours]:
        entry = j.post(Event.from_eventbridge(e))
    assert entry.source == ENTRY_SUMMARY_FILED and entry.source_ref == "SHP-1042"
    debit = sum(ln.amount.minor for ln in entry.lines if ln.side.name == "DEBIT")
    credit = sum(ln.amount.minor for ln in entry.lines if ln.side.name == "CREDIT")
    assert debit == credit
    payable = [ln for ln in entry.lines if ln.account.startswith("2") and ln.side.name == "CREDIT"]
    assert sum(ln.amount.minor for ln in payable) == 456934      # 4,474.90 + 69.40 + 25.04 owed to the broker
    assert {ln.supplier_code for ln in payable} == {"KCB"}         # where day 26's paid bill looks for it
