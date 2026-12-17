"""The spans client against botocore's own model of the CloudWatch Logs API.

The Stubber checks every request we send against the service model (so `limit` on StartQuery and
epoch seconds for startTime are real parameters), and replays responses written by hand from the
API reference in tests/fixtures/cloudwatch_logs/. Nothing here talks to AWS."""
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.stub import Stubber

from integrations.cloudwatch_spans import client as sc
from tests.conftest import load_json

REC = load_json("cloudwatch_logs/insights_queries.json")
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = datetime(2026, 12, 31, 22, tzinfo=timezone.utc)


@pytest.fixture()
def logs():
    c = boto3.client("logs", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    with Stubber(c) as s:
        yield c, s


def expect_query(s, group, query, start, end, limit=10000):
    s.add_response("start_query", REC["start_query"],
                   {"logGroupName": group, "startTime": int(start.timestamp()), "endTime": int(end.timestamp()),
                    "queryString": query, "limit": limit})


def results(s, name):
    s.add_response("get_query_results", REC[name], {"queryId": REC["start_query"]["queryId"]})


def test_spans_poll_until_complete_and_skip_events_that_are_not_json(logs):
    c, s = logs
    expect_query(s, "aws/spans", sc.SPANS_QUERY, START, END)
    results(s, "running")
    results(s, "spans_complete")
    slept = []
    got = sc.SpansClient(c, sleep=slept.append).spans(START, END)
    assert [g["spanId"] for g in got] == [x["spanId"] for x in load_json("ops/usage_shipments.json")["spans"][:3]]
    assert slept == [1.0]
    s.assert_no_pending_responses()


def test_runtime_usage_reads_the_vended_usage_log_group(logs):
    c, s = logs
    group = "/aws/vendedlogs/bedrock-agentcore/runtime/USAGE_LOGS/truemargin_triage"
    expect_query(s, group, sc.USAGE_QUERY, START, END)
    results(s, "usage_complete")
    got = sc.SpansClient(c, sleep=lambda _: None).runtime_usage(group, START, END)
    assert [g["session.id"] for g in got] == [x["session.id"] for x in load_json("ops/usage_shipments.json")["runtime_usage"][:2]]


def test_a_failed_query_is_an_error_not_an_empty_month(logs):
    c, s = logs
    expect_query(s, "aws/spans", sc.SPANS_QUERY, START, END)
    results(s, "failed")
    with pytest.raises(sc.QueryFailed, match="Failed"):
        sc.SpansClient(c, sleep=lambda _: None).spans(START, END)


def test_a_query_that_never_finishes_gives_up(logs):
    c, s = logs
    expect_query(s, "aws/spans", sc.SPANS_QUERY, START, END)
    for _ in range(3):
        results(s, "running")
    with pytest.raises(sc.QueryFailed, match="still running"):
        sc.SpansClient(c, sleep=lambda _: None, max_polls=3).spans(START, END)


def test_a_full_page_splits_the_window_in_half(logs, monkeypatch):
    c, s = logs
    monkeypatch.setattr(sc, "LIMIT", 3)        # the recorded page holds 4 rows: as good as full
    mid = START + (END - START) / 2
    expect_query(s, "aws/spans", sc.SPANS_QUERY, START, END, limit=3)
    results(s, "spans_complete")
    for a, b in ((START, mid), (mid, END)):
        s.add_response("start_query", REC["start_query"],
                       {"logGroupName": "aws/spans", "startTime": int(a.timestamp()), "endTime": int(b.timestamp()),
                        "queryString": sc.SPANS_QUERY, "limit": 3})
        results(s, "usage_complete")
    got = sc.SpansClient(c, sleep=lambda _: None).spans(START, END)
    assert len(got) == 4 and mid - START == timedelta(days=15, hours=11)
