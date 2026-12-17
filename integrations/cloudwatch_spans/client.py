"""Read agent spans (and AgentCore Runtime usage logs) back out of CloudWatch Logs with Logs Insights.

With Transaction Search on, X-Ray writes every span as one JSON log event to the `aws/spans` log
group. A Logs Insights query (StartQuery, then GetQueryResults until it is Complete) returns them
as rows of {field, value}; the span itself is the `@message` field. A query returns at most 10,000
rows, so the window is split in half until each part fits.

The query only selects TrueMargin's runtimes (their service names start with `truemargin_`). The
contract tests stub the logs client with botocore's Stubber against recorded responses written
from the documented shape, not captured live. [confirm] the @message layout on a real aws/spans
event before trusting the cost numbers.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

SPANS_QUERY = "fields @message | filter @message like /truemargin_/ | sort @timestamp asc | limit 10000"
USAGE_QUERY = "fields @message | filter @message like /agent.runtime.vcpu.hours.used/ | limit 10000"
LIMIT = 10000


class QueryFailed(RuntimeError):
    pass


class SpansClient:
    def __init__(self, client=None, region: str | None = None, *, sleep=time.sleep, poll_s: float = 1.0,
                 max_polls: int = 60):
        if client is None:
            import boto3
            client = boto3.client("logs", region_name=region)
        self._c, self._sleep, self._poll, self._max = client, sleep, poll_s, max_polls

    def _run(self, log_group: str, query: str, start: datetime, end: datetime) -> list[dict]:
        qid = self._c.start_query(logGroupName=log_group, startTime=int(start.timestamp()),
                                  endTime=int(end.timestamp()), queryString=query, limit=LIMIT)["queryId"]
        for _ in range(self._max):
            r = self._c.get_query_results(queryId=qid)
            status = r["status"]
            if status == "Complete":
                return [{f["field"]: f["value"] for f in row} for row in r.get("results", [])]
            if status in ("Failed", "Cancelled", "Timeout", "Unknown"):
                raise QueryFailed(f"Logs Insights query {qid} ended {status}")
            self._sleep(self._poll)
        raise QueryFailed(f"Logs Insights query {qid} still running after {self._max} polls")

    def messages(self, log_group: str, query: str, start: datetime, end: datetime) -> list[dict]:
        rows = self._run(log_group, query, start, end)
        if len(rows) >= LIMIT and end - start > timedelta(minutes=2):
            mid = start + (end - start) / 2
            return self.messages(log_group, query, start, mid) + self.messages(log_group, query, mid, end)
        out = []
        for row in rows:
            try:
                out.append(json.loads(row["@message"]))
            except (KeyError, ValueError):
                continue                       # not a JSON event: nothing to count
        return out

    def spans(self, start: datetime, end: datetime, log_group: str = "aws/spans") -> list[dict]:
        return self.messages(log_group, SPANS_QUERY, start, end)

    def runtime_usage(self, log_group: str, start: datetime, end: datetime) -> list[dict]:
        return self.messages(log_group, USAGE_QUERY, start, end)
