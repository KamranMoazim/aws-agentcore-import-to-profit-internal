"""Inventory at weighted average cost (day 14). One code bundle, two entry points.

    on_event   EventBridge rules:
                 "Receipt stored" (source truemargin.receiving)   value the PO's new receipts
                 "Freight Billed", "Entry Summary Filed"          true up the shipment's layers
                 (source truemargin)
    api        GET /inventory/{sku}/cost                          the average, layers, movements

Everything it writes goes through inventory.apply_movement / apply_true_up, which lock the SKU's
row, so a repeated event replays and two events for one SKU at once are applied one at a time.
A missing input (the match has not run yet, no exchange rate, no valued receipt to true up) is
raised: EventBridge retries it, then parks it in the dead-letter queue. Anything the stock
cannot take is refused, logged and put in front of a person (ops.exception), not retried.
"""
from __future__ import annotations

import json
import logging
from datetime import date

from db import wac_repo
from db.purchasing_repo import NotFound
from db.runtime import data_api_from_env
from truemargin.inventory.landed_stub import NotReady
from truemargin.money import Money

log = logging.getLogger()
log.setLevel(logging.INFO)

RECEIPT_SOURCE, RECEIPT_STORED = "truemargin.receiving", "Receipt stored"
LEDGER_SOURCE = "truemargin"
BILLS = {"Freight Billed": ("freight", "billed_on"), "Entry Summary Filed": ("duty", "filed_on")}
_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def _bill(detail_type: str, d: dict) -> tuple[str, Money, str, date, bool]:
    cost, when = BILLS[detail_type]
    if cost == "freight":
        amount = Money.of(str(d["amount"]), "USD")
    else:
        amount = sum((Money.of(str(d.get(k) or "0"), "USD") for k in ("duty", "mpf", "hmf")), Money.zero("USD"))
    return cost, amount, str(d["event_id"]), date.fromisoformat(str(d[when])[:10]), bool(d.get("final", True))


def on_event(event, _context=None):
    source, kind, d = event.get("source"), event.get("detail-type"), event.get("detail") or {}
    db = database()
    if source == RECEIPT_SOURCE and kind == RECEIPT_STORED:
        po = str(d.get("poNumber") or "").strip().upper()
        if not po:
            log.warning(json.dumps({"wac": "skipped", "reason": "no poNumber", "eventId": event.get("id")}))
            return {"status": "skipped"}
        try:
            out = wac_repo.value_po(db, po, by=f"event:{event.get('id', '')}")
        except NotReady as e:
            log.info(json.dumps({"wac": "not_ready", "poNumber": po, "reason": str(e)}))
            raise                                   # retried by EventBridge, then the dead-letter queue
        except wac_repo.Refused as e:
            log.error(json.dumps({"wac": "refused", "poNumber": po, "reason": str(e)}))
            return {"status": "refused", "reason": str(e)}
        log.info(json.dumps({"wac": out["outcome"], "poNumber": po, "layers": out["layers"],
                             "exceptionsRaised": out.get("exceptionsRaised", [])}, default=str))
        return {"status": "ok", **out}
    if source == LEDGER_SOURCE and kind in BILLS:
        shp = str(d.get("shipment_ref") or "").strip().upper()
        try:
            cost, amount, ref, on, final = _bill(kind, d)
        except (KeyError, ValueError, TypeError) as e:
            log.error(json.dumps({"wac": "skipped", "reason": f"bad {kind}: {e}", "eventId": event.get("id")}))
            return {"status": "skipped"}
        try:
            out = wac_repo.true_up(db, shp, cost, amount, ref, on, final=final, by=f"event:{event.get('id', '')}")
        except NotReady as e:
            log.info(json.dumps({"wac": "not_ready", "shipmentRef": shp, "reason": str(e)}))
            raise
        except wac_repo.Refused as e:
            wac_repo.raise_exception(db, key=f"inventory:{ref}:true_up_refused", type_="inventory.true_up_refused",
                                     title=f"{shp}: {kind} {ref} could not be applied to stock", owner="controller",
                                     evidence={"event": d, "refused": str(e)}, shipment_ref=shp, amount=amount)
            log.error(json.dumps({"wac": "refused", "shipmentRef": shp, "reason": str(e)}))
            return {"status": "refused", "reason": str(e)}
        log.info(json.dumps({k: out[k] for k in ("ref", "outcome", "toStock", "toSold", "toQuarantine")}))
        return {"status": "ok", **out}
    log.warning(json.dumps({"wac": "skipped", "reason": f"not for this Lambda: {source} {kind}"}))
    return {"status": "skipped"}


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, default=str)}


def api(event, _context=None):
    route = event.get("routeKey", "")
    if route != "GET /inventory/{sku}/cost":
        return _resp(404, {"errors": [f"no route {route}"]})
    sku = ((event.get("pathParameters") or {}).get("sku") or "").strip().upper()
    try:
        return _resp(200, wac_repo.cost_view(database(), sku))
    except NotFound:
        return _resp(404, {"errors": [f"no stock valued for {sku}"]})
