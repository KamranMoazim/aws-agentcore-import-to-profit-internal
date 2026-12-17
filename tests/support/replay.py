"""Replay recorded HTTP exchanges for an API client, in order, and check each request.

A recording is JSON: {"exchanges": [{"request": {"method", "path", "query"}, "response":
{"status", "headers", "body"}}]}. `path` is relative to the client's base URL. A request that
does not match the next exchange fails the test, so the recording also pins down which
calls the client makes, in which order, with which query.
"""
from __future__ import annotations

import json
import urllib.parse

from integrations.cin7.client import Response


class ReplayTransport:
    def __init__(self, recording: dict, base_url: str, *, required_headers: tuple[str, ...] = ()):
        self.exchanges = list(recording["exchanges"])
        self.base_url = base_url
        self.required_headers = required_headers
        self.sent: list[dict] = []

    def send(self, method: str, url: str, headers: dict[str, str]) -> Response:
        assert url.startswith(self.base_url), url
        parsed = urllib.parse.urlsplit(url[len(self.base_url):])
        got = {"method": method, "path": parsed.path,
               "query": {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}}
        for h in self.required_headers:
            assert headers.get(h), f"missing header {h}"
        self.sent.append({**got, "headers": dict(headers)})
        assert self.exchanges, f"unexpected extra request {got}"
        ex = self.exchanges.pop(0)
        assert got == ex["request"], f"expected {ex['request']}, got {got}"
        res = ex["response"]
        body = res["body"]
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        return Response(res["status"], {k.lower(): v for k, v in res.get("headers", {}).items()}, data)

    @property
    def done(self) -> bool:
        return not self.exchanges
