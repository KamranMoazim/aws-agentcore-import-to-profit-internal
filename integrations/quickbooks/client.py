"""QuickBooks Online Accounting API v3, the calls TrueMargin needs to send a daily journal.

    api       https://sandbox-quickbooks.api.intuit.com/v3/company/{realmId}/   (sandbox)
              https://quickbooks.api.intuit.com/v3/company/{realmId}/           (production)
    tokens    https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer
    every     ?minorversion=75, Authorization: Bearer <access token>, Accept: application/json

    POST journalentry?requestid=...       create one JournalEntry
    GET  query?query=select * from JournalEntry where DocNumber = '...'
    GET  preferences                      AccountingInfoPrefs.BookCloseDate: the books' closing date

Tokens. The access token lasts about an hour. The refresh token rotates: a refresh can answer
with a new refresh token, and from then on only the new one works. So the new value is saved
to Secrets Manager before the access token it came with is used, and only one refresh runs at
a time (the sync Lambda has a concurrency of one). `invalid_grant` means the connection is gone
(revoked, or idle past its lifetime): a person has to connect QuickBooks again.

Writes. Every create carries a `requestid` (at most 50 characters, unique per company). When
QuickBooks sees a requestid again, it returns the response to the first request and does not
create a second journal. The client never makes one up: the caller owns it, so a retry after
a timeout reuses it.

What a failure means for the caller:

    Unknown     timeout, connection dropped, 5xx      the journal may or may not exist: look it up
    Throttled   429                                   not done; try later
    Rejected    400 (ValidationFault and friends)     not done, and the same body will fail again
    Reconnect   invalid_grant, or 401 after refresh   nothing can be sent until a person reconnects

Plain urllib, no SDK. Secrets live in one object whose repr hides them; they never go into a log
line, an exception message or a return value.
"""
from __future__ import annotations

import base64
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Callable, Protocol

from truemargin.books_sync import REQUEST_ID_MAX, dumps, valid_doc_number

SANDBOX_BASE = "https://sandbox-quickbooks.api.intuit.com"
PRODUCTION_BASE = "https://quickbooks.api.intuit.com"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
MINOR_VERSION = "75"
REFRESH_EARLY_S = 120           # refresh a little before the access token runs out
USER_AGENT = "truemargin-qbo/1.0"
NOT_CONFIGURED = "REPLACE_ME"


class QboError(Exception):
    pass


class NotConfigured(QboError):
    pass


class Unknown(QboError):
    """We can't tell whether QuickBooks did the work."""


class Throttled(QboError):
    pass


class Rejected(QboError):
    def __init__(self, status: int, fault_type: str, code: str, message: str):
        super().__init__(f"QuickBooks refused it ({status} {fault_type} {code}): {message}")
        self.status, self.fault_type, self.code, self.message = status, fault_type, code, message


class Reconnect(QboError):
    pass


@dataclass(frozen=True)
class Credentials:
    client_id: str
    client_secret: str = field(repr=False)
    realm_id: str = ""
    refresh_token: str = field(default="", repr=False)
    environment: str = "sandbox"

    def __repr__(self) -> str:
        return (f"Credentials(client_id={self.client_id!r}, realm_id={self.realm_id!r}, "
                f"environment={self.environment!r}, client_secret='****', refresh_token='****')")

    @property
    def configured(self) -> bool:
        vals = (self.client_id, self.client_secret, self.realm_id, self.refresh_token)
        return all(vals) and NOT_CONFIGURED not in vals

    @property
    def base_url(self) -> str:
        if self.environment not in ("sandbox", "production"):
            raise QboError("environment must be sandbox or production")
        return SANDBOX_BASE if self.environment == "sandbox" else PRODUCTION_BASE

    @classmethod
    def from_secret_string(cls, text: str) -> "Credentials":
        try:
            d = json.loads(text)
            return cls(str(d["client_id"]).strip(), str(d["client_secret"]).strip(), str(d["realm_id"]).strip(),
                       str(d["refresh_token"]).strip(), str(d.get("environment") or "sandbox").strip())
        except (ValueError, KeyError, TypeError) as e:
            raise QboError("the QuickBooks secret must be JSON with client_id, client_secret, realm_id and "
                           "refresh_token") from e

    def to_secret_string(self) -> str:
        return json.dumps({"client_id": self.client_id, "client_secret": self.client_secret,
                           "realm_id": self.realm_id, "refresh_token": self.refresh_token,
                           "environment": self.environment})


class TokenStore(Protocol):
    def load(self) -> Credentials: ...
    def save(self, creds: Credentials) -> None: ...


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self):
        return json.loads(self.body or b"null", parse_float=Decimal)


class Transport(Protocol):
    def send(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response: ...


class UrllibTransport:
    def __init__(self, timeout_s: float = 20.0):
        self.timeout_s = timeout_s

    def send(self, method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:  # noqa: S310 (fixed https hosts)
                return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read())


_NOT_KNOWN = (TimeoutError, socket.timeout, ConnectionError, urllib.error.URLError, OSError)


def _fault(res: Response) -> tuple[str, str, str]:
    try:
        f = res.json().get("Fault") or {}
        err = (f.get("Error") or [{}])[0]
        return str(f.get("type", "")), str(err.get("code", "")), str(err.get("Detail") or err.get("Message") or "")[:300]
    except (ValueError, AttributeError):
        return "", "", ""


class QuickBooks:
    def __init__(self, store: TokenStore, transport: Transport | None = None,
                 clock: Callable[[], float] = time.time):
        self.store = store
        self.transport = transport or UrllibTransport()
        self.clock = clock
        self._creds: Credentials | None = None
        self._access: str | None = None
        self._expires_at = 0.0
        self.refreshes = 0

    # ---- tokens ------------------------------------------------------------------------

    def creds(self) -> Credentials:
        if self._creds is None:
            c = self.store.load()
            if not c.configured:
                raise NotConfigured("QuickBooks is not connected yet: put the app's keys, the realm id and a "
                                    "refresh token in the secret")
            self._creds = c
        return self._creds

    def refresh(self) -> None:
        c = self.creds()
        basic = base64.b64encode(f"{c.client_id}:{c.client_secret}".encode()).decode()
        form = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": c.refresh_token}).encode()
        try:
            res = self.transport.send("POST", TOKEN_URL, {
                "Authorization": f"Basic {basic}", "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT}, form)
        except _NOT_KNOWN as e:
            raise Unknown(f"token refresh did not answer: {type(e).__name__}") from None
        if res.status == 200:
            d = res.json()
            new = replace(c, refresh_token=str(d.get("refresh_token") or c.refresh_token))
            if new.refresh_token != c.refresh_token:
                self.store.save(new)           # first: the old refresh token may already be dead
            self._creds = new
            self._access = str(d["access_token"])
            self._expires_at = self.clock() + int(d.get("expires_in", 3600))
            self.refreshes += 1
            return
        try:
            err = str((res.json() or {}).get("error", ""))
        except ValueError:
            err = ""
        if res.status in (400, 401) and err in ("invalid_grant", "invalid_client"):
            raise Reconnect(f"QuickBooks refused the refresh token ({err}): connect QuickBooks again")
        if res.status == 429:
            raise Throttled("token endpoint throttled")
        raise Unknown(f"token refresh answered HTTP {res.status}")

    def _token(self) -> str:
        if self._access is None or self.clock() >= self._expires_at - REFRESH_EARLY_S:
            self.refresh()
        return self._access  # type: ignore[return-value]

    # ---- calls -------------------------------------------------------------------------

    def _url(self, path: str, query: dict[str, str]) -> str:
        c = self.creds()
        q = urllib.parse.urlencode({**query, "minorversion": MINOR_VERSION}, quote_via=urllib.parse.quote)
        return f"{c.base_url}/v3/company/{urllib.parse.quote(c.realm_id, safe='')}/{path}?{q}"

    def _send(self, method: str, path: str, query: dict[str, str], body: bytes | None) -> Response:
        url = self._url(path, query)
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {self._token()}", "Accept": "application/json",
                       "User-Agent": USER_AGENT}
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                res = self.transport.send(method, url, headers, body)
            except _NOT_KNOWN as e:
                raise Unknown(f"{method} {path} did not answer: {type(e).__name__}") from None
            if res.status == 401 and attempt == 1:
                self._access = None             # expired early or revoked: refresh once, same request
                continue
            if res.status == 401:
                raise Reconnect("QuickBooks rejected a fresh access token: connect QuickBooks again")
            if res.status == 429:
                raise Throttled(f"{method} {path} throttled")
            if res.status >= 500:
                raise Unknown(f"{method} {path} answered HTTP {res.status}")
            if res.status >= 400:
                raise Rejected(res.status, *_fault(res))
            return res
        raise AssertionError("unreachable")

    def create_journal(self, body: dict, request_id: str) -> dict:
        if not request_id or len(request_id) > REQUEST_ID_MAX:
            raise ValueError(f"a requestid is 1 to {REQUEST_ID_MAX} characters")
        res = self._send("POST", "journalentry", {"requestid": request_id}, dumps(body))
        je = res.json().get("JournalEntry")
        if not je or not je.get("Id"):
            raise Unknown("QuickBooks answered 200 without a JournalEntry id")
        return je

    def find_journals(self, doc_number: str) -> list[dict]:
        if not valid_doc_number(doc_number):
            raise ValueError("only TrueMargin doc numbers are looked up")    # nothing user-made in the query
        q = f"select * from JournalEntry where DocNumber = '{doc_number}'"
        res = self._send("GET", "query", {"query": q}, None)
        return list((res.json().get("QueryResponse") or {}).get("JournalEntry") or [])

    def book_close_date(self) -> date | None:
        res = self._send("GET", "preferences", {}, None)
        d = ((res.json().get("Preferences") or {}).get("AccountingInfoPrefs") or {}).get("BookCloseDate")
        return date.fromisoformat(str(d)[:10]) if d else None


class SecretsManagerStore:
    """The QuickBooks secret: {"client_id", "client_secret", "realm_id", "refresh_token", "environment"}."""

    def __init__(self, client, secret_id: str):
        self.client, self.secret_id = client, secret_id

    def load(self) -> Credentials:
        return Credentials.from_secret_string(self.client.get_secret_value(SecretId=self.secret_id)["SecretString"])

    def save(self, creds: Credentials) -> None:
        self.client.put_secret_value(SecretId=self.secret_id, SecretString=creds.to_secret_string())
