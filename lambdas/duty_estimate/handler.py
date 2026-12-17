"""Duty estimate at departure: an EventBridge rule on day 6's "ContainerLoaded".

Every container of a shipment announces it is loaded; the shipment gets one departure estimate
(the database refuses a second). The estimate prices the lines for the expected entry date
(the latest ETA) and lists any rate change between today and then.
"""
from __future__ import annotations

import logging
from datetime import date, datetime

from db import duty_repo
from db.purchasing_repo import NotFound

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None


def handler(event, _context=None, *, db=None):
    if db is None:
        global _db
        if _db is None:
            from db.runtime import data_api_from_env
            _db = data_api_from_env()
        db = _db
    detail = event.get("detail") or {}
    ref = str(detail.get("shipmentRef") or "").upper()
    if not ref:
        return {"skipped": "no shipmentRef"}
    at = detail.get("at") or event.get("time")
    try:
        on = datetime.fromisoformat(str(at).replace("Z", "+00:00")).date() if at else date.today()
    except ValueError:
        return {"skipped": f"unreadable time {at!r}"}
    try:
        saved = duty_repo.estimate_shipment(db, ref, estimated_on=on, reason="departure")
    except NotFound:
        return {"skipped": f"{ref} not found"}
    if saved is None:
        return {"shipmentRef": ref, "estimated": False, "reason": "departure estimate already made"}
    est = saved.estimate
    log.info("duty estimate %s v%s: %s, complete=%s", ref, saved.version, est.total, est.complete)
    return {"shipmentRef": ref, "estimated": True, "version": saved.version, "total": str(est.total.as_decimal()),
            "complete": est.complete, "problems": [p.code for p in est.problems]}
