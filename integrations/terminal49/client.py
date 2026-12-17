"""Terminal49 API v2 client. JSON:API documents, token auth.

Only what TrueMargin needs: create a tracking request, read it back, read a container's
transport events (paged with ``links.next``), and list a shipment's containers.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urljoin

from integrations.http import HttpError, Response, Transport, urllib_transport

BASE = "https://api.terminal49.com/v2/"
MAX_PAGES = 20


@dataclass(frozen=True)
class TrackingRequestResult:
    id: str
    status: str                  # pending, awaiting_manifest, created, failed, tracking_stopped
    failed_reason: str | None
    request_type: str
    request_number: str
    scac: str | None
    shipment_id: str | None      # set once status is 'created'
    raw: dict


class Terminal49:
    def __init__(self, api_key: str, transport: Transport | None = None, base: str = BASE):
        if not api_key:
            raise ValueError("Terminal49 API key is empty")
        self._key = api_key
        self._send = transport or urllib_transport()
        self._base = base

    # -- plumbing --
    def _request(self, method: str, path_or_url: str, body: dict | None = None) -> dict:
        url = path_or_url if path_or_url.startswith("https://") else urljoin(self._base, path_or_url)
        headers = {"Authorization": f"Token {self._key}", "Accept": "application/vnd.api+json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/vnd.api+json"
            data = json.dumps(body).encode()
        r: Response = self._send(method, url, headers, data)
        if r.status >= 400:
            raise HttpError(r.status, r.body, url)
        return r.json() or {}

    # -- tracking requests --
    def create_tracking_request(self, *, request_type: str, request_number: str, scac: str | None,
                                ref_numbers: list[str] | None = None) -> TrackingRequestResult:
        if request_type not in ("bill_of_lading", "booking_number", "container"):
            raise ValueError(f"unknown request_type {request_type}")
        attrs = {"request_type": request_type, "request_number": request_number}
        if scac:
            attrs["scac"] = scac
        if ref_numbers:
            attrs["ref_numbers"] = ref_numbers
        doc = self._request("POST", "tracking_requests", {"data": {"type": "tracking_request", "attributes": attrs}})
        return _tracking_request(doc["data"])

    def get_tracking_request(self, tr_id: str) -> TrackingRequestResult:
        return _tracking_request(self._request("GET", f"tracking_requests/{tr_id}")["data"])

    # -- shipments and containers --
    def shipment(self, shipment_id: str) -> dict:
        return self._request("GET", f"shipments/{shipment_id}?include=containers")

    def transport_events(self, container_id: str) -> list[dict]:
        """Every transport event of a container, following ``links.next``. Each item keeps its
        JSON:API shape; ``included`` resources (locations, vessels) ride along under ``_included``."""
        out: list[dict] = []
        url: str | None = f"containers/{container_id}/transport_events?include=location,vessel"
        for _ in range(MAX_PAGES):
            doc = self._request("GET", url)
            included = doc.get("included", [])
            for item in doc.get("data", []):
                out.append({**item, "_included": included})
            url = (doc.get("links") or {}).get("next")
            if not url:
                return out
        raise RuntimeError(f"more than {MAX_PAGES} pages of transport events for container {container_id}")


def _tracking_request(d: dict) -> TrackingRequestResult:
    a = d.get("attributes", {})
    rel = (d.get("relationships") or {}).get("tracked_object", {}).get("data") or {}
    return TrackingRequestResult(
        id=d["id"], status=a.get("status", "pending"), failed_reason=a.get("failed_reason"),
        request_type=a.get("request_type", ""), request_number=a.get("request_number", ""),
        scac=a.get("scac"), shipment_id=rel.get("id") if rel.get("type") == "shipment" else None, raw=d)
