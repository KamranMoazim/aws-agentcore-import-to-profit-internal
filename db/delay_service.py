"""Day 7 glue: after tracking applies events, decide (rules) whether a shipment is now late;
when it is, find the orders it hurts (Shopify + arithmetic), ask the agent to explain, check
the agent's answer, and store everything for a person to review."""
from __future__ import annotations

import json
import logging
from typing import Callable, Protocol

from db import delay_repo
from db.executor import Executor
from db.tracking_service import Applied
from integrations.shopify import orders as shop_orders
from integrations.shopify.client import Shopify
from truemargin.logistics import delay_draft as agent_draft
from truemargin.logistics import order_impact
from truemargin.logistics.delays import Delay

log = logging.getLogger(__name__)

SOURCE = "truemargin.logistics"
DETAIL_TYPE = "Shipment Delayed"

# (facts) -> the model's raw text. In AWS this is InvokeAgentRuntime on the delay-impact agent.
AgentCall = Callable[[dict], str]


class Events(Protocol):
    def put_events(self, Entries: list[dict]) -> dict: ...


def shipments_touched(out: Applied) -> list[str]:
    refs = [e["shipment_ref"] for e in out.etas] + [i.container.shipment_ref for i in out.events]
    return list(dict.fromkeys(refs))


def after_tracking(db: Executor, out: Applied, events: Events | None) -> list[dict]:
    """Assess each shipment the events touched. A new delay goes out as one EventBridge event."""
    found = []
    for ref in shipments_touched(out):
        delay, delay_id = delay_repo.detect(db, ref)
        if delay_id is None:
            continue
        detail = {"shipmentRef": ref, "delayId": delay_id, "delayKey": delay.key, **delay.as_dict()}
        found.append(detail)
        if events is not None:
            events.put_events(Entries=[{"Source": SOURCE, "DetailType": DETAIL_TYPE,
                                        "Detail": json.dumps(detail, default=str)}])
    return found


def facts(db: Executor, ref: str, delay: Delay, shop: Shopify | None, *,
          lead_days: int = order_impact.DEFAULT_LEAD_DAYS) -> dict:
    """Everything the agent may talk about, computed here. The agent sees this and nothing else."""
    box = delay_repo.inbound(db, ref)
    notes = []
    if box.unmapped:
        notes.append(f"Supplier codes without a confirmed SKU are not counted: {', '.join(box.unmapped)}")
    lines: list[order_impact.OrderLine] = []
    stock: dict[str, int] = {}
    if shop is None:
        notes.append("Shopify is not connected yet: no orders were read")
    elif box.units:
        skus = sorted(box.units)
        lines = shop_orders.order_lines(shop.open_orders(skus), set(skus))
        stock = shop.stock(skus)
    imp = order_impact.impact(lines=lines, on_hand=stock, inbound=box.units, original_eta=delay.original_eta,
                              current_eta=delay.current_eta, lead_days=lead_days)
    return {"shipmentRef": ref, "delay": delay.as_dict(), "inbound": box.units, "leadDays": lead_days,
            "impact": imp.as_dict(), "notes": notes + list(imp.notes)}


def explain(db: Executor, delay_id: int, ref: str, shop: Shopify | None, agent: AgentCall | None) -> dict:
    d = delay_repo.assess(db, ref)
    f = facts(db, ref, d, shop)
    impact_id = delay_repo.save_impact(db, delay_id, f)
    if agent is None:
        return {"impactId": impact_id, "status": "computed", "facts": f}
    try:
        text = agent(f)
        checked = agent_draft.check(f, agent_draft.parse(text))
        status = delay_repo.save_draft(db, impact_id, checked.as_dict())
    except Exception as e:                      # the facts stay; a person can still act on them
        log.warning("delay-impact agent failed for %s: %s", ref, type(e).__name__)
        status = delay_repo.save_draft(db, impact_id, None, failed=f"agent failed: {type(e).__name__}")
    return {"impactId": impact_id, "status": status, "facts": f}
