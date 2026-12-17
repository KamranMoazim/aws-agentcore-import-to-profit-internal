"""Day 20: the QuickBooks Online client against recorded exchanges built from the API's documented shapes."""
import base64
import json
import urllib.parse
from datetime import date

import pytest

from integrations.quickbooks import client as q
from tests.support.qbo import MemoryStore, REALM, client, creds
from tests.unit.test_books_sync import ACCOUNTS, DEC28, VENDORS, dec28_lines
from truemargin import books_sync as bs

J = bs.summarize(dec28_lines(), DEC28, 1, ACCOUNTS, VENDORS)
RID = bs.request_id(J.doc_number, bs.payload_hash(J.payload()))
VALUES = {"request_id": RID, "doc_number": J.doc_number}


def make(*recs, **kw):
    return client(*recs, values=VALUES, **kw)


def test_success_refreshes_once_then_creates_with_the_requestid():
    qbo, t, _ = make("success.json")
    assert qbo.book_close_date() == date(2026, 11, 30)
    je = qbo.create_journal(bs.body(J, RID), RID)
    assert je["Id"] == "1482" and t.done
    token, prefs, create = t.sent
    assert token["headers"]["Authorization"] == "Basic " + base64.b64encode(
        b"ABtestclientid:test-client-secret").decode()
    assert urllib.parse.parse_qs(token["body"].decode()) == {"grant_type": ["refresh_token"],
                                                             "refresh_token": ["RT1-sandbox-0001"]}
    assert create["query"] == {"requestid": RID, "minorversion": "75"}
    assert create["headers"]["Authorization"] == "Bearer eyJ.sandbox-access-0001"
    assert create["headers"]["Content-Type"] == "application/json"
    assert json.loads(create["body"])["DocNumber"] == "TM-20261228-01"


def test_the_access_token_is_reused_until_it_nearly_runs_out():
    now = [1_000_000.0]
    qbo, t, _ = make("success.json", clock=lambda: now[0])
    qbo.book_close_date()
    now[0] += 3000                                   # an hour minus 10 minutes: still good
    qbo.create_journal(bs.body(J, RID), RID)
    assert [s["url"] for s in t.sent] == ["token", "preferences", "journalentry"]
    assert qbo.refreshes == 1


def test_a_timeout_is_unknown_not_failed():
    qbo, t, _ = make("timeout_then_found.json")
    qbo.book_close_date()
    with pytest.raises(q.Unknown):
        qbo.create_journal(bs.body(J, RID), RID)
    found = qbo.find_journals(J.doc_number)
    assert t.done and bs.judge(found, J, RID).one["Id"] == "1482"
    assert t.sent[-1]["query"]["query"] == "select * from JournalEntry where DocNumber = 'TM-20261228-01'"


def test_timeout_then_not_found_resends_with_the_same_requestid():
    qbo, t, _ = make("timeout_then_not_found.json")
    qbo.book_close_date()
    with pytest.raises(q.Unknown):
        qbo.create_journal(bs.body(J, RID), RID)
    assert qbo.find_journals(J.doc_number) == []
    qbo.book_close_date()
    qbo.create_journal(bs.body(J, RID), RID)
    first, second = t.creates()
    assert first["query"]["requestid"] == second["query"]["requestid"] == RID
    assert first["body"] == second["body"] and t.done


def test_a_rotated_refresh_token_is_saved_before_it_is_used():
    store = MemoryStore()
    qbo, t, store = make("token_refresh.json", store=store)
    qbo.book_close_date()
    je = qbo.create_journal(bs.body(J, RID), RID)
    assert je["Id"] == "1482" and t.done
    assert [c.refresh_token for c in store.saved] == ["RT1-sandbox-0002"]
    urls = [s["url"] for s in t.sent]
    assert urls == ["token", "preferences", "journalentry", "token", "journalentry"]
    second_refresh = t.sent[3]
    assert urllib.parse.parse_qs(second_refresh["body"].decode())["refresh_token"] == ["RT1-sandbox-0001"]
    assert t.sent[4]["headers"]["Authorization"] == "Bearer eyJ.sandbox-access-0002"
    assert t.sent[2]["query"]["requestid"] == t.sent[4]["query"]["requestid"]


def test_an_unchanged_refresh_token_is_not_written_back():
    qbo, _, store = make("success.json")
    qbo.book_close_date()
    assert store.saved == []


def test_invalid_grant_means_connect_again_and_nothing_is_saved():
    qbo, t, store = make("reconnect.json")
    with pytest.raises(q.Reconnect):
        qbo.book_close_date()
    assert store.saved == [] and t.done


def test_a_validation_fault_is_rejected_with_its_code():
    qbo, _, _ = make("rejected.json")
    qbo.book_close_date()
    with pytest.raises(q.Rejected) as e:
        qbo.create_journal(bs.body(J, RID), RID)
    assert (e.value.status, e.value.fault_type, e.value.code) == (400, "ValidationFault", "2500")
    assert "element id 88" in e.value.message


def test_429_is_throttled_and_5xx_is_unknown():
    qbo, _, _ = make("throttled.json")
    qbo.book_close_date()
    with pytest.raises(q.Throttled):
        qbo.create_journal(bs.body(J, RID), RID)
    qbo, _, _ = make("server_error.json")
    qbo.book_close_date()
    with pytest.raises(q.Unknown):
        qbo.create_journal(bs.body(J, RID), RID)


def test_a_journal_with_our_number_that_isnt_ours_is_told_apart():
    qbo, _, _ = make("not_ours.json")
    qbo.book_close_date()
    with pytest.raises(q.Unknown):
        qbo.create_journal(bs.body(J, RID), RID)
    f = bs.judge(qbo.find_journals(J.doc_number), J, RID)
    assert f.one is None and [je["Id"] for je in f.others] == ["1477"]


def test_closed_books_are_read_from_preferences():
    qbo, _, _ = make("closed_period.json")
    assert qbo.book_close_date() == date(2026, 12, 31)


def test_only_truemargin_doc_numbers_go_into_a_query():
    qbo, t, _ = make("success.json")
    with pytest.raises(ValueError):
        qbo.find_journals("TM-20261228-01' or DocNumber > '")
    assert t.sent == []


def test_requestid_length_is_checked_before_anything_is_sent():
    qbo, t, _ = make("success.json")
    with pytest.raises(ValueError):
        qbo.create_journal({}, "x" * 51)
    assert t.sent == []


def test_secrets_never_show_in_repr_and_an_unfilled_secret_is_not_configured():
    c = creds()
    assert "test-client-secret" not in repr(c) and "RT1-sandbox" not in repr(c)
    assert c.configured
    blank = q.Credentials("REPLACE_ME", "REPLACE_ME", "REPLACE_ME", "REPLACE_ME")
    assert not blank.configured
    with pytest.raises(q.NotConfigured):
        q.QuickBooks(MemoryStore(blank), transport=None).book_close_date()
    round_trip = q.Credentials.from_secret_string(c.to_secret_string())
    assert round_trip == c and round_trip.base_url == q.SANDBOX_BASE
    with pytest.raises(q.QboError) as e:
        q.Credentials.from_secret_string('{"client_secret": "s3cret"}')
    assert "s3cret" not in str(e.value)
    assert REALM in c.realm_id


def test_production_uses_the_production_host():
    c = q.Credentials("a", "b", "1", "r", "production")
    assert c.base_url == "https://quickbooks.api.intuit.com"
    with pytest.raises(q.QboError):
        _ = q.Credentials("a", "b", "1", "r", "staging").base_url
