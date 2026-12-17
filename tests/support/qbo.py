"""Replay recorded QuickBooks Online exchanges (day 20).

A recording is {"exchanges": [{"request": {...}, "response": {...}} | {"request": {...}, "timeout": true}]}.
`request.url` is "token" for the OAuth token endpoint, otherwise the path under
/v3/company/{realm}/ (journalentry, query, preferences). `query` is matched exactly, minorversion
included. Values written {{request_id}} or {{doc_number}} are filled in from the test, because
the requestid is derived from the journal's content.

A request that does not match the next exchange fails the test, so a recording also pins down
which calls the client makes and in which order: a lookup before a resend, the same requestid
on both sends, a refresh before the retry of a 401.
"""
from __future__ import annotations

import json
import urllib.parse

from integrations.quickbooks.client import (Credentials, QuickBooks, Response, SANDBOX_BASE, TOKEN_URL)
from tests.conftest import load_json

REALM = "9341455212345678"


def creds(refresh="RT1-sandbox-0001") -> Credentials:
    return Credentials("ABtestclientid", "test-client-secret", REALM, refresh, "sandbox")


class MemoryStore:
    def __init__(self, c: Credentials | None = None):
        self.current = c or creds()
        self.saved: list[Credentials] = []

    def load(self) -> Credentials:
        return self.current

    def save(self, c: Credentials) -> None:
        self.saved.append(c)
        self.current = c


def _fill(obj, values: dict):
    text = json.dumps(obj)
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return json.loads(text)


class QboReplay:
    def __init__(self, *recordings: str, values: dict | None = None):
        self.exchanges = []
        for name in recordings:
            self.exchanges += load_json(f"quickbooks/{name}")["exchanges"]
        self.values = values or {}
        self.sent: list[dict] = []

    def send(self, method, url, headers, body):
        if url == TOKEN_URL:
            got = {"method": method, "url": "token", "query": {}}
        else:
            prefix = f"{SANDBOX_BASE}/v3/company/{REALM}/"
            assert url.startswith(prefix), url
            parts = urllib.parse.urlsplit(url[len(prefix):])
            got = {"method": method, "url": parts.path,
                   "query": {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}}
        self.sent.append({**got, "headers": dict(headers), "body": body})
        assert self.exchanges, f"unexpected extra request {got}"
        ex = _fill(self.exchanges.pop(0), self.values)
        want = {"method": ex["request"]["method"], "url": ex["request"]["url"], "query": ex["request"].get("query", {})}
        assert got == want, f"expected {want}, got {got}"
        if ex.get("timeout"):
            raise TimeoutError("timed out")
        res = ex["response"]
        data = json.dumps(res["body"]).encode() if not isinstance(res["body"], str) else res["body"].encode()
        return Response(res["status"], {k.lower(): v for k, v in res.get("headers", {}).items()}, data)

    @property
    def done(self) -> bool:
        return not self.exchanges

    def creates(self) -> list[dict]:
        return [s for s in self.sent if s["url"] == "journalentry"]


def client(*recordings: str, values: dict | None = None, store: MemoryStore | None = None, clock=lambda: 1_000_000.0):
    t = QboReplay(*recordings, values=values)
    store = store or MemoryStore()
    return QuickBooks(store, t, clock=clock), t, store


class FakeQbo:
    """An in-memory QuickBooks company for runs that send many journals (day 20 DB tests).

    It keeps journals by Id, answers a repeated requestid with the first response, as QuickBooks
    does, and finds journals by DocNumber. `on_create` scripts what happens to the next creates:
    "ok", "timeout" (lost before QuickBooks saw it) or "commit_then_timeout" (saved, answer lost).
    """

    def __init__(self, close: str | None = "2026-11-30", on_create: list[str] | None = None):
        self.close = close
        self.on_create = list(on_create or [])
        self.journals: dict[str, dict] = {}
        self.by_request: dict[str, dict] = {}
        self.next_id = 1500
        self.sent: list[dict] = []

    def _ok(self, body: dict) -> Response:
        return Response(200, {"content-type": "application/json"}, json.dumps(body).encode())

    def send(self, method, url, headers, body):
        if url == TOKEN_URL:
            self.sent.append({"url": "token"})
            return self._ok({"token_type": "bearer", "expires_in": 3600, "x_refresh_token_expires_in": 8726400,
                             "refresh_token": "RT1-sandbox-0001", "access_token": "eyJ.fake"})
        prefix = f"{SANDBOX_BASE}/v3/company/{REALM}/"
        parts = urllib.parse.urlsplit(url[len(prefix):])
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        self.sent.append({"url": parts.path, "query": query, "body": body})
        if parts.path == "preferences":
            return self._ok({"Preferences": {"AccountingInfoPrefs": {"BookCloseDate": self.close}}})
        if parts.path == "query":
            doc = query["query"].rsplit("'", 2)[1]
            found = [je for je in self.journals.values() if je["DocNumber"] == doc]
            return self._ok({"QueryResponse": {"JournalEntry": found, "maxResults": len(found)} if found else {}})
        assert parts.path == "journalentry" and method == "POST", parts.path
        rid = query["requestid"]
        if rid in self.by_request:
            return self._ok({"JournalEntry": self.by_request[rid]})
        action = self.on_create.pop(0) if self.on_create else "ok"
        if action == "timeout":
            raise TimeoutError("timed out")
        sent = json.loads(body)
        total = sum(float(ln["Amount"]) for ln in sent["Line"]
                    if ln["JournalEntryLineDetail"]["PostingType"] == "Debit")
        je = {**sent, "Id": str(self.next_id), "SyncToken": "0", "TotalAmt": round(total, 2)}
        self.next_id += 1
        self.journals[je["Id"]] = je
        self.by_request[rid] = je
        if action == "commit_then_timeout":
            raise TimeoutError("timed out after QuickBooks saved it")
        return self._ok({"JournalEntry": je})

    def creates(self) -> list[dict]:
        return [s for s in self.sent if s["url"] == "journalentry"]


def fake(**kw):
    t = FakeQbo(**kw)
    return QuickBooks(MemoryStore(), t, clock=lambda: 1_000_000.0), t
