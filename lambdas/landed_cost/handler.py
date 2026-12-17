"""Landed cost, recomputed when a shipment's costs change (day 10).

Runs on the events that change what a shipment cost, each put on the bus after its change is
committed:

    Costs Accrued        freight and duty accrued at departure (day 9): the first estimate
    Freight Billed       a forwarder's bill replaced the accrual, or billed free time (day 9)
    Entry Summary Filed  the broker's 7501: duty, MPF and HMF are now actual (day 8)

Free time accrued when the empty comes back is recomputed by the freight-accrual Lambda itself,
in the same invocation, so the run can't start before the cost lines are written.

A run that would change nothing makes no new version. A shipment that can't be costed yet (a
line not mapped to a SKU, a yuan PO with no rate) says why and is retried by the next event.
"""
from __future__ import annotations

import logging

from db import costing_repo, freight_repo
from db.purchasing_repo import NotFound

log = logging.getLogger()
log.setLevel(logging.INFO)

TAKES = ("Costs Accrued", "Freight Billed", "Entry Summary Filed")
_db = None


def handler(event, _context=None, *, db=None):
    if db is None:
        global _db
        if _db is None:
            from db.runtime import data_api_from_env
            _db = data_api_from_env()
        db = _db
    kind = event.get("detail-type")
    if kind not in TAKES:
        return {"skipped": f"not an event this function takes: {kind!r}"}
    ref = str((event.get("detail") or {}).get("shipment_ref") or "").upper()
    if not ref:
        return {"skipped": "no shipment_ref"}
    try:
        out = costing_repo.run(db, ref, reason=kind)
    except NotFound as e:
        return {"skipped": str(e)}
    except (costing_repo.NoRate, freight_repo.Invalid) as e:
        log.warning("%s: %s", ref, e)
        return {"shipmentRef": ref, "waiting": str(e)}
    log.info("landed cost %s: version %s %s, changed %s", ref, out["version"], out["basis"], out["changed"])
    return out
