"""Test doubles for the Mercury API, built on the recorded fixtures in tests/fixtures/mercury/.

RecordedTransport answers HTTP calls from fixture files, so the real MercuryClient (headers,
JSON, Decimal amounts, errors, paging) runs unchanged. FakeBank keeps state between calls the
way the bank would: one request per idempotency key, and a status a test can move.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from integrations.mercury import MercuryClient, MercuryTimeout
from integrations.mercury.client import dumps, loads

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "mercury"
TOKEN = "secret-token:mercury_sandbox_wma_test_only"
ACCOUNT = "7f3c2a10-5b8e-4d1a-9c6f-0a1b2c3d4e5f"
KEYSTONE = "4b9e1c22-8f0d-4a6b-b1e3-5c7d9e0f1a2b"
REQUEST = "c81f5e0a-2d47-4b9c-8e13-6a0b7c9d2e41"


def fixture(name: str) -> dict:
    return loads((FIX / name).read_bytes())


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


class RecordedTransport:
    """routes: {(METHOD, path_regex): fixture name or (status, fixture) or exception}."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[dict] = []

    def __call__(self, method, url, headers, body, timeout_s):
        u = urlparse(url)
        self.calls.append({"method": method, "url": url, "path": u.path, "query": parse_qs(u.query),
                           "headers": headers, "body": body})
        for (m, pattern), answer in self.routes.items():
            if m == method and re.fullmatch(pattern, u.path):
                if isinstance(answer, list):          # a sequence of answers, one per call
                    answer = answer.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                status, name = answer if isinstance(answer, tuple) else (200, answer)
                return status, raw(name)
        return 404, raw("error.404.json")


class FakeBank:
    """A Mercury account that remembers requests by idempotency key."""

    def __init__(self, recipient_fixture: str = "recipient.keystone.json"):
        self.recipient = fixture(recipient_fixture)
        self.requests: dict[str, dict] = {}            # idempotency key -> request
        self.posts = 0
        self.timeout_next_post = False

    def transport(self, method, url, headers, body, timeout_s):
        path = urlparse(url).path
        if method == "GET" and re.fullmatch(r".*/recipient/[0-9a-f-]+", path):
            return 200, json.dumps(self.recipient).encode()
        if method == "POST" and path.endswith("/request-send-money"):
            self.posts += 1
            req = loads(body)
            key = req["idempotencyKey"]
            if key not in self.requests:
                n = len(self.requests)
                self.requests[key] = {"requestId": f"c81f5e0a-2d47-4b9c-8e13-6a0b7c9d2e{40 + n:02d}",
                                      "accountId": ACCOUNT, "recipientId": req["recipientId"],
                                      "requestedByUserId": "5e2a9c10-7b3d-4f8e-a1c6-0d9e8f7a6b52",
                                      "paymentMethod": req["paymentMethod"], "amount": req["amount"],
                                      "status": "pendingApproval", "reviews": [], "memo": req.get("note"),
                                      "createdAt": "2026-11-02T15:04:11Z"}
            if self.timeout_next_post:
                self.timeout_next_post = False
                raise MercuryTimeout("read timed out")
            return 200, _dump(self.requests[key])
        if method == "GET" and path.endswith("/request-send-money"):
            return 200, _dump({"requests": list(self.requests.values()), "page": {}})
        m = re.fullmatch(r".*/request-send-money/([0-9a-f-]+)", path)
        if method == "GET" and m:
            for r in self.requests.values():
                if r["requestId"] == m.group(1):
                    return 200, _dump(r)
        return 404, raw("error.404.json")

    def client(self) -> tuple[MercuryClient, str]:
        return MercuryClient(TOKEN, transport=self.transport), ACCOUNT

    def set_status(self, status: str, reviewer: str = "a6d4b2e0-1c3f-4e5a-9b7d-8c6e4f2a0b13") -> None:
        for r in self.requests.values():
            r["status"] = status
            if status in ("approved", "rejected"):
                r["reviews"] = [{"reviewerUserId": reviewer, "status": status, "reviewedAt": "2026-11-02T18:22:40Z"}]

    def by_key(self, key: str) -> dict:
        return copy.deepcopy(self.requests[key])


def _dump(obj) -> bytes:
    return dumps(obj)
