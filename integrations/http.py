"""The smallest HTTP layer the integrations need, with a seam for tests.

A transport is ``(method, url, headers, body_bytes) -> Response``. Production uses urllib from
the standard library (nothing to bundle into the Lambda). Tests pass a ``Recorded`` transport
that answers from fixture files and keeps every request it saw.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Protocol


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    def json(self):
        return json.loads(self.body or b"null")


class Transport(Protocol):
    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response: ...


class HttpError(RuntimeError):
    def __init__(self, status: int, body: bytes, url: str):
        super().__init__(f"HTTP {status} from {url}: {body[:300]!r}")
        self.status, self.body, self.url = status, body, url

    @property
    def retryable(self) -> bool:
        return self.status == 429 or self.status >= 500


def urllib_transport(timeout_s: float = 10.0) -> Transport:
    def send(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as r:  # noqa: S310 (https only, fixed hosts)
                return Response(r.status, r.read(), dict(r.headers))
        except urllib.error.HTTPError as e:
            return Response(e.code, e.read(), dict(e.headers or {}))
    return send


@dataclass
class Recorded:
    """Answers from a routing function and keeps a log of requests."""
    route: Callable[[str, str, dict, bytes | None], Response]
    calls: list[tuple[str, str, dict, bytes | None]] = field(default_factory=list)

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        return self.route(method, url, headers, body)
