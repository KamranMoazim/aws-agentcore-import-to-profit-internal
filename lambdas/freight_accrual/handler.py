"""Freight accruals, on day 6's events.

    ContainerLoaded     the shipment is on the water: accrue its freight at the quote and its duty
                        at the departure estimate, and announce "Loaded On Board" and "Costs
                        Accrued" for the books (day 17). Once per shipment, however many boxes.
    ContainerClosedOut  the empty is back: keep demurrage and detention from the terminal's dates
                        as accrued cost lines (not booked until they're invoiced, see ADR 0009),
                        and recompute the landed cost with them (day 10).

The duty estimate runs on the same ContainerLoaded (day 8). Whichever Lambda gets there first
makes it, the other finds it made; a clash on the database's one-departure-estimate rule fails
this invocation and EventBridge retries it.

A shipment with no quote can't be accrued: the invocation says so and nothing is announced; a
person loads the quote and calls POST /shipments/{ref}/freight-estimate, and the next box's
loading (or a retry) accrues it.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime

from db import costing_repo, duty_repo, freight_repo
from db.purchasing_repo import NotFound

log = logging.getLogger()
log.setLevel(logging.INFO)

LOADED = "ContainerLoaded"
CLOSED_OUT = "ContainerClosedOut"
_db = None
_events = None


def _clients():
    global _db, _events
    if _db is None:
        import boto3

        from db.runtime import data_api_from_env
        _db, _events = data_api_from_env(), boto3.client("events")
    return _db, _events


def publish(events, entries: list[dict]) -> None:
    if not entries:
        return
    resp = events.put_events(Entries=[{"Source": e["Source"], "DetailType": e["DetailType"],
                                       "Detail": json.dumps(e["Detail"])} for e in entries])
    if resp.get("FailedEntryCount"):
        raise RuntimeError(f"{resp['FailedEntryCount']} event(s) were not accepted")


def _day(at) -> date | None:
    try:
        return datetime.fromisoformat(str(at).replace("Z", "+00:00")).date() if at else None
    except ValueError:
        return None


def _landed_cost(db, ref: str) -> dict:
    """Free time changes the landed cost, and no event goes out for it (it isn't booked yet), so
    the landed cost is recomputed here (day 10). A shipment that can't be costed yet says why."""
    try:
        r = costing_repo.run(db, ref, reason="free time accrued")
        return {"version": r["version"], "basis": r["basis"], "changed": r["changed"]}
    except (costing_repo.NoRate, freight_repo.Invalid, NotFound) as e:
        return {"waiting": str(e)}


def handler(event, _context=None, *, db=None, events=None):
    if db is None or events is None:
        d, e = _clients()
        db, events = db or d, events or e
    kind = event.get("detail-type")
    detail = event.get("detail") or {}
    ref = str(detail.get("shipmentRef") or "").upper()
    if not ref:
        return {"skipped": "no shipmentRef"}
    try:
        if kind == LOADED:
            on = _day(detail.get("at") or event.get("time"))
            if duty_repo.latest_estimate(db, ref) is None and on is not None:
                duty_repo.estimate_shipment(db, ref, estimated_on=on, reason="departure")
            acc = freight_repo.accrue_departure(db, ref, on=on)
            publish(events, acc.events)
            log.info("accrued %s: %s lines, %s", ref, acc.lines, acc.notes)
            return {"shipmentRef": ref, "accrued": acc.lines, "events": [e["DetailType"] for e in acc.events],
                    "notes": acc.notes}
        if kind == CLOSED_OUT:
            box = str(detail.get("containerNumber") or "").upper()
            acc = freight_repo.accrue_free_time(db, box, shipment_ref=ref)
            out = {"shipmentRef": ref, "containerNumber": box, "accrued": acc.lines, "notes": acc.notes}
            if acc.lines:
                out["landedCost"] = _landed_cost(db, ref)
            return out
    except NotFound as e:
        return {"skipped": str(e)}
    except freight_repo.NoQuote as e:
        log.warning("%s", e)
        return {"shipmentRef": ref, "accrued": 0, "waiting": str(e)}
    return {"skipped": f"not an event this function takes: {kind!r}"}
