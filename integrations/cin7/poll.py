"""One poll of Cin7 Core: purchases changed since the last poll, their receipts, the ASN check.

    1. since = cursor - 15 minutes (or 7 days back on the first run)
    2. purchaseList?UpdatedSince=since, page by page
    3. for each purchase that is one of our POs and has stock received: advanced-purchase?ID=
    4. store each AUTHORISED receipt (new, duplicate or changed version); skip DRAFT counts
    5. purchase RECEIVED or later in Cin7: our PO is closed for receiving
    6. re-run the ASN check for every shipment those POs are in; raise exceptions
    7. publish one "Receipt stored" event per PO with a stored receipt or just closed (day 12's
       match runs on it)
    8. cursor = the time this poll started

The overlap in step 1 is deliberate: clocks differ and a purchase saved during the last poll
may carry an earlier LastUpdatedDate. So the same receipt comes back, and anything else that
touches a purchase (a put-away, a note, an attachment) also brings it back. The content hash
makes that harmless. The cursor moves only after a poll completes, so a failed poll is
simply repeated.

Events go out for every PO with a receipt in this poll, a repeat sighting included: delivery is at least once,
and the match that consumes them does nothing when its inputs have not changed. Publishing
before the cursor moves means a failed publish is repeated by the next poll, not lost.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable

from db import receiving_repo, shipments_repo
from db.executor import Executor
from integrations.cin7.client import Cin7Client
from integrations.cin7.receipts import our_po_number, parse_advanced_purchase

SYSTEM, STREAM = "cin7", "purchases"
OVERLAP = timedelta(minutes=15)
FIRST_LOOKBACK = timedelta(days=7)
NOTHING_RECEIVED = {"NOT AVAILABLE", "VOIDED"}


def poll(db: Executor, client: Cin7Client, now: datetime,
         publish: Callable[[list[dict]], None] | None = None) -> dict:
    if now.tzinfo is None:
        raise ValueError("poll time must be timezone-aware (UTC)")
    cursor = receiving_repo.get_cursor(db, SYSTEM, STREAM)
    since = (cursor - OVERLAP) if cursor else (now - FIRST_LOOKBACK)
    out: dict = {"since": since.isoformat(), "purchases": 0, "ignored": [], "receipts": [], "drafts": [],
                 "problems": [], "closed": [], "shipments": {}, "exceptionsRaised": []}
    touched: set[str] = set()
    for row in client.purchase_list(updated_since=since):
        out["purchases"] += 1
        po = our_po_number(row.get("OrderNumber", ""))
        if not po or not receiving_repo.po_exists(db, po):
            out["ignored"].append(str(row.get("OrderNumber") or row.get("ID")))
            continue
        if str(row.get("StockReceivedStatus") or "").upper() in NOTHING_RECEIVED:
            continue                    # nothing counted yet; save the call
        parsed = parse_advanced_purchase(client.advanced_purchase(str(row["ID"])))
        for r in parsed.receipts:
            saved = receiving_repo.save_receipt(db, r, seen_at=now)
            out["receipts"].append({"taskId": saved.task_id, "poNumber": po, "version": saved.version,
                                    "outcome": saved.outcome})
        out["drafts"].extend(parsed.drafts)
        out["problems"].extend(parsed.problems)
        if parsed.closed and receiving_repo.mark_po_received(db, po):
            out["closed"].append(po)
        touched.add(po)
    for ref in shipments_repo.refs_for_pos(db, sorted(touched)):
        rep, raised = receiving_repo.refresh(db, ref)
        out["shipments"][ref] = [f"{f.code}:{f.sku}" for f in rep.findings]
        out["exceptionsRaised"].extend(raised)
    events = [{"poNumber": po, "taskIds": sorted({r["taskId"] for r in out["receipts"] if r["poNumber"] == po}),
               "closed": po in out["closed"], "polledAt": now.isoformat()} for po in sorted(touched)]
    events = [e for e in events if e["taskIds"] or e["closed"]]      # a draft count alone changes nothing
    if publish and events:
        publish(events)
    out["published"] = [e["poNumber"] for e in events] if publish else []
    receiving_repo.set_cursor(db, SYSTEM, STREAM, now)
    out["calls"] = client.calls
    return out
