"""Tracking API: the carrier side of a shipment, its containers, and where they are.

    PUT  /shipments/{shipmentRef}/bills        carrier SCAC, master and house B/L, vessel, ISF, ETA
    POST /shipments/{shipmentRef}/containers   add a container (check digit verified), start its workflow
    GET  /shipments/{shipmentRef}/tracking     milestones per container, ETA, flags

IAM auth, like the other back-office routes. PUT /bills starts a Terminal49 tracking request
for the master B/L when the API key is set; a house B/L alone is stored and never sent.
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from db import tracking_repo, tracking_service
from db.purchasing_repo import NotFound
from db.tracking_aws import start_execution, terminal49_secret
from integrations.http import HttpError
from integrations.terminal49.client import Terminal49

_db = None
_sfn = None


def clients():
    global _db, _sfn
    if _db is None:
        import boto3

        from db.runtime import data_api_from_env
        _db, _sfn = data_api_from_env(), boto3.client("stepfunctions")
    return _db, _sfn


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def _ts(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def handler(event, _context=None, *, db=None, sfn=None, client=None):
    if db is None:
        db, sfn = clients()
    route = event.get("routeKey", "")
    ref = ((event.get("pathParameters") or {}).get("shipmentRef") or "").upper()
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _resp(400, {"errors": ["body is not JSON"]})
    try:
        if route == "PUT /shipments/{shipmentRef}/bills":
            return bills(db, ref, body, client)
        if route == "POST /shipments/{shipmentRef}/containers":
            return add_container(db, sfn, ref, body)
        if route == "GET /shipments/{shipmentRef}/tracking":
            return _resp(200, tracking_repo.timeline(db, ref))
    except NotFound as e:
        return _resp(404, {"errors": [str(e)]})
    except (tracking_repo.Invalid, ValueError) as e:
        return _resp(400, {"errors": [str(e)], **({"suggestion": e.__cause__.suggestion}
                                                  if getattr(e.__cause__, "suggestion", None) else {})})
    return _resp(404, {"errors": [f"no route {route}"]})


def bills(db, ref: str, body: dict, client: Terminal49 | None) -> dict:
    req = tracking_repo.record_bills(
        db, ref, carrier_scac=body.get("carrierScac"), mbl=body.get("masterBl"), hbl=body.get("houseBl"),
        vessel=body.get("vessel"), voyage=body.get("voyage"), isf_filed_at=_ts(body.get("isfFiledAt")),
        eta=_ts(body.get("eta")), mode=body.get("mode", "FCL"))
    if req is None:
        return _resp(202, {"shipmentRef": ref, "tracking": None,
                           "message": "Stored. Only the house B/L is known; ask the forwarder for the carrier's "
                                      "master B/L to start tracking."})
    out = {"shipmentRef": ref, "tracking": {"type": req.request_type, "number": req.request_number,
                                            "scac": req.scac}, "warnings": list(req.warnings)}
    if client is None:
        key = terminal49_secret().get("api_key") if os.environ.get("T49_SECRET_ARN") else None
        client = Terminal49(key) if key else None
    if client is None:
        out["message"] = "Stored. The Terminal49 API key isn't set, so no tracking request was sent."
        return _resp(200, out)
    try:
        tr = client.create_tracking_request(request_type=req.request_type, request_number=req.request_number,
                                            scac=req.scac, ref_numbers=[ref])
    except HttpError as e:
        return _resp(502, {**out, "errors": [f"Terminal49 refused the tracking request: HTTP {e.status}"]})
    tracking_repo.save_tracking_request(db, ref, provider_id=tr.id, request_type=tr.request_type,
                                       request_number=tr.request_number, scac=tr.scac, status=tr.status,
                                       failed_reason=tr.failed_reason, provider_shipment_id=tr.shipment_id)
    out["tracking"]["status"] = tr.status
    return _resp(200, out)


def add_container(db, sfn, ref: str, body: dict) -> dict:
    c = tracking_repo.add_container(db, ref, body.get("containerNumber", ""),
                                    container_type=body.get("containerType"), seal_number=body.get("sealNumber", ""))
    arn = os.environ.get("STATE_MACHINE_ARN")
    name = start_execution(sfn, arn, c) if arn and sfn is not None else None
    if name:
        tracking_repo.set_execution(db, c.id, name)
    return _resp(201, {"shipmentRef": ref, "containerNumber": c.number, "state": c.state.value, "execution": name})
