"""Mercury API client for the one thing TrueMargin asks the bank to do: queue an ACH payment
that a person must approve in Mercury before any money moves.

Endpoints used (docs.mercury.com, API v1):
  POST /account/{accountId}/request-send-money   create a send-money approval request
  GET  /request-send-money/{requestId}           read one (status: pendingApproval, approved,
                                                  rejected, cancelled)
  GET  /request-send-money?accountId=&status=    list, paged with start_after
  GET  /recipient/{recipientId}                  the payee's bank record, held by Mercury

Auth is the API token as a bearer token ("Authorization: Bearer secret-token:..."). The token
TrueMargin holds is a custom token with only the RequestSendMoney scope: it can ask, it cannot
send, and it needs no IP whitelist (a Lambda outside a VPC has no fixed IP). Mercury also
requires the approver to be a different user from the one who created the token.

Amounts are JSON numbers in US dollars. They go out as exact decimal text and come back parsed
as Decimal, so no float ever holds a payment amount.

There is no client method to cancel a send-money request: the documented cancel endpoint
(POST /approval-requests/{id}/cancel) belongs to the general Approval Requests API, whose
documented action types are recipients and reimbursements. A queued payment is stopped by the
controller rejecting it in Mercury, and TrueMargin reads the outcome.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Any, Callable, Protocol

SANDBOX = "https://api-sandbox.mercury.com/api/v1"
PRODUCTION = "https://api.mercury.com/api/v1"
_HOSTS = {"api-sandbox.mercury.com", "api.mercury.com"}
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
METHODS = {"ach", "check", "domesticWire", "internationalWire", "realTimePayment"}
NOTE_MAX, MEMO_MAX = 280, 299


class MercuryError(Exception):
    def __init__(self, status: int, message: str, body: Any = None):
        super().__init__(f"Mercury {status}: {message}")
        self.status, self.message, self.body = status, message, body


class MercuryTimeout(Exception):
    """No answer. The request may or may not have reached the bank."""


class Transport(Protocol):
    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None,
                 timeout_s: float) -> tuple[int, bytes]: ...


class UrllibTransport:
    def __call__(self, method, url, headers, body, timeout_s):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:   # noqa: S310 (https only, host checked)
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (TimeoutError, urllib.error.URLError) as e:
            raise MercuryTimeout(str(e)) from e


def dumps(obj: Any) -> bytes:
    """JSON with Decimal written as its exact text: {"amount":4152.00}. A float is refused."""
    marks: dict[str, str] = {}

    def walk(o: Any) -> Any:
        if isinstance(o, float):
            raise TypeError("no floats in a payment request")
        if isinstance(o, Decimal):
            key = f"__dec{len(marks)}__"
            marks[key] = format(o, "f")
            return key
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [walk(v) for v in o]
        return o

    text = json.dumps(walk(obj), separators=(",", ":"))
    for key, num in marks.items():
        text = text.replace(f'"{key}"', num)
    return text.encode()


def loads(raw: bytes) -> Any:
    return json.loads(raw or b"null", parse_float=Decimal)


def note_marker(idempotency_key: str) -> str:
    return f"[tm:{idempotency_key}]"


class MercuryClient:
    def __init__(self, token: str, *, base_url: str = SANDBOX, transport: Transport | None = None,
                 timeout_s: float = 10.0):
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme != "https" or parsed.hostname not in _HOSTS:
            raise ValueError(f"not a Mercury API base URL: {base_url}")
        if not token:
            raise ValueError("no Mercury token")
        self._auth = "Bearer " + (token if token.startswith("secret-token:") else f"secret-token:{token}")
        self.base_url = base_url.rstrip("/")
        self.transport: Transport = transport or UrllibTransport()
        self.timeout_s = timeout_s

    # ---- transport ----------------------------------------------------------------------
    def _request(self, method: str, path: str, body: dict | None = None, query: dict | None = None) -> Any:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        headers = {"Authorization": self._auth, "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = dumps(body)
        status, raw = self.transport(method, url, headers, data, self.timeout_s)
        payload = loads(raw) if raw else None
        if status >= 400:
            msg = (payload or {}).get("message") or (payload or {}).get("errors") if isinstance(payload, dict) else raw
            raise MercuryError(status, str(msg), payload)
        return payload

    @staticmethod
    def _id(value: str, what: str) -> str:
        if not _UUID.match(value or ""):
            raise ValueError(f"{what} must be a UUID, got {value!r}")
        return value

    # ---- send money with approval ---------------------------------------------------------
    def request_send_money(self, account_id: str, *, recipient_id: str, amount: Decimal, idempotency_key: str,
                           payment_method: str = "ach", note: str | None = None,
                           external_memo: str | None = None) -> dict:
        if not isinstance(amount, Decimal):
            raise TypeError("amount is a Decimal")
        if amount < Decimal("0.01") or amount != amount.quantize(Decimal("0.01")):
            raise ValueError(f"amount {amount} must be at least 0.01 with at most 2 decimals")
        if payment_method not in METHODS:
            raise ValueError(f"unknown payment method {payment_method}")
        if payment_method in ("domesticWire", "internationalWire"):
            raise ValueError("wires need a purpose object; TrueMargin prepares wires as instructions instead")
        if not idempotency_key:
            raise ValueError("every request carries an idempotency key")
        marker = note_marker(idempotency_key)
        full_note = f"{note} {marker}" if note else marker
        if len(full_note) > NOTE_MAX:
            raise ValueError(f"note is {len(full_note)} characters; Mercury allows {NOTE_MAX}")
        body: dict[str, Any] = {"recipientId": self._id(recipient_id, "recipient_id"), "amount": amount,
                                "paymentMethod": payment_method, "idempotencyKey": idempotency_key,
                                "note": full_note}
        if external_memo:
            body["externalMemo"] = external_memo[:MEMO_MAX]
        return self._request("POST", f"/account/{self._id(account_id, 'account_id')}/request-send-money", body)

    def get_send_money_request(self, request_id: str) -> dict:
        return self._request("GET", f"/request-send-money/{self._id(request_id, 'request_id')}")

    def list_send_money_requests(self, *, account_id: str | None = None, status: str | None = None,
                                 start_after: str | None = None, limit: int | None = None) -> dict:
        return self._request("GET", "/request-send-money",
                             query={"accountId": account_id, "status": status, "start_after": start_after,
                                    "limit": limit})

    def find_request(self, account_id: str, idempotency_key: str, *, max_pages: int = 10) -> dict | None:
        """After a timeout: did our request reach the bank? Look for our marker in the note."""
        marker, after = note_marker(idempotency_key), None
        for _ in range(max_pages):
            page = self.list_send_money_requests(account_id=account_id, start_after=after)
            for r in page.get("requests", []):
                if marker in (r.get("memo") or "") or marker in (r.get("note") or ""):
                    return r
            after = (page.get("page") or {}).get("nextPage")
            if not after:
                return None
        return None

    def submit_once(self, account_id: str, *, sleep: Callable[[float], None] = lambda s: None,
                    **kwargs) -> tuple[dict, str]:
        """Create the request, surviving a timeout without asking the bank twice.

        Returns (request, how): how is "created", "found_after_timeout" or "retried".
        A timeout is not a failure: first look the request up by its marker, and only if
        the bank has no such request, send it again with the same idempotency key.
        """
        try:
            return self.request_send_money(account_id, **kwargs), "created"
        except MercuryTimeout:
            sleep(2.0)
            found = self.find_request(account_id, kwargs["idempotency_key"])
            if found:
                return found, "found_after_timeout"
            return self.request_send_money(account_id, **kwargs), "retried"

    # ---- recipients (read only) -------------------------------------------------------------
    def get_recipient(self, recipient_id: str) -> dict:
        return self._request("GET", f"/recipient/{self._id(recipient_id, 'recipient_id')}")
