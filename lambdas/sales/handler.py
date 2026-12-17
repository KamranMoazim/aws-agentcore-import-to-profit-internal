"""Sales Lambda: Shopify orders and refunds, cost layers from receipts, and the landed cost
true-up when a bill lands. EventBridge -> SQS truemargin-sales -> here, one message at a time.

Two buses feed the queue. Shopify's partner event bus carries orders/create and refunds/create;
TrueMargin's own events (on the default bus) carry Goods Received, Freight Billed and Entry
Summary Filed, the same events the posting Lambda books. This Lambda waits until the posting
Lambda has booked them, then does the sales side.
"""
from __future__ import annotations

import json
import logging
import os

from db import ledger_repo, sales_repo
from db.runtime import data_api_from_env
from integrations.shopify_events import events as shopify
from truemargin import ledger, margin, posting
from truemargin.money import Money

log = logging.getLogger()
log.setLevel(logging.INFO)

_db = None

PERMANENT = (ledger.Invalid, ledger.Unbalanced, ledger_repo.KeyReused, ledger_repo.Refused)

# Stand-ins until the carrier's invoices and Shopify's payouts are read (named in ADR 0019):
# Shopify Payments' US online rate, and a label price per unit by product size.
COSTS = margin.CostsToServe(
    fee_bp=290, fee_fixed=Money(30, "USD"),
    label_per_unit={"OAK-SIDE-NAT": Money(2400, "USD"), "LAMP-CER-SAGE": Money(1150, "USD"),
                    "THROW-LIN-130": Money(725, "USD"), "THROW-LIN-150": Money(725, "USD")},
    label_default=Money(950, "USD"))


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def _accept_test() -> bool:
    return os.environ.get("ACCEPT_TEST_ORDERS", "false").lower() == "true"


def _shopify(db, envelope: dict) -> sales_repo.Done:
    hook = shopify.from_eventbridge(envelope)
    if hook.topic == shopify.ORDERS_CREATE:
        if hook.payload.get("test") and not _accept_test():
            return sales_repo.Done("skipped", str(hook.payload.get("name")))
        return sales_repo.record_order(db, hook, COSTS)
    if hook.topic == shopify.REFUNDS_CREATE:
        return sales_repo.record_refund(db, hook)
    return sales_repo.Done("skipped", hook.topic)


def _truemargin(db, envelope: dict) -> sales_repo.Done:
    event = posting.Event.from_eventbridge(envelope)
    if event.type == "Goods Received":
        return sales_repo.record_layers(db, event)
    if event.type in sales_repo.TRUE_UP_TYPES:
        return sales_repo.true_up(db, event)
    return sales_repo.Done("skipped", event.type)


def handle(db, envelope: dict) -> str:
    """Returns "recorded", "replayed", "skipped", "waiting" or "refused"."""
    source = str(envelope.get("source") or "")
    try:
        done = _shopify(db, envelope) if source.startswith(shopify.PARTNER_PREFIX) else _truemargin(db, envelope)
    except (shopify.NotShopify, posting.Unsupported, KeyError) as e:
        log.warning("not an event this Lambda takes: %s", e)
        return "refused"
    except posting.NotReady as e:
        log.info("waiting: %s", e)
        return "waiting"
    except PERMANENT as e:
        detail = envelope.get("detail") or {}
        key = f"sales:{envelope.get('id')}"
        log.warning("refused %s: %s", key, e)
        sales_repo.raise_exception(db, key, f"{envelope.get('detail-type')} could not be recorded: {e}",
                                   {"source": source, "detail_type": envelope.get("detail-type"), "reason": str(e),
                                    "detail": detail}, detail.get("shipment_ref"))
        return "refused"
    log.info("%s %s%s", done.what, done.ref, f" -> entry #{done.entry_id}" if done.entry_id else "")
    return done.what


def handler(event, _context=None):
    failures = []
    db = database()
    for record in event.get("Records", []):
        if handle(db, json.loads(record["body"])) == "waiting":
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
