"""Cin7 Core JSON to TrueMargin receipts and stock levels.

An advanced purchase in Cin7 can be received in several passes. Each pass is a "stock
received" task with its own TaskID, a status and lines; a line is a quantity of a product
counted into a location, where "Location: Bin" names the bin. Only AUTHORISED tasks are
receipts: a DRAFT is a count in progress, and a VOIDED one never happened.

Field names follow the v2 API reference. The help centre spells a few line fields
differently for simple purchases (DateReceived, IsReceived, Batch); both spellings are read.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

from truemargin.inventory.stock import StockLevel
from truemargin.receiving.receipt import BadReceipt, Count, Receipt, parse_quantity, split_location

SOURCE = "cin7"
# Cin7 purchase status once the warehouse has finished receiving it.
CLOSED = frozenset({"RECEIVED", "INVOICED", "CREDITED", "COMPLETED"})
PO_NUMBER = re.compile(r"^PO-\d{4,}$")


@dataclass(frozen=True)
class Parsed:
    purchase_id: str
    po_number: str
    status: str
    receipts: tuple[Receipt, ...]
    drafts: tuple[str, ...]          # TaskIDs still being counted
    problems: tuple[str, ...]        # tasks we could not read, with the reason

    @property
    def closed(self) -> bool:
        return self.status in CLOSED


def parse_time(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    t = datetime.fromisoformat(text)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def parse_date(value) -> date | None:
    t = parse_time(value)
    return t.date() if t else None


def our_po_number(order_number: str) -> str | None:
    """The 3PL keys our PO number into Cin7's OrderNumber; other clients' orders are not ours."""
    n = (order_number or "").strip().upper()
    return n if PO_NUMBER.match(n) else None


def _line(ln: dict, key: str, *alts: str):
    for k in (key, *alts):
        if k in ln:
            return ln[k]
    return None


def parse_advanced_purchase(doc: dict) -> Parsed:
    purchase_id = str(doc.get("ID") or "")
    po = our_po_number(doc.get("OrderNumber", "")) or ""
    status = str(doc.get("Status") or "").upper()
    updated = parse_time(doc.get("LastUpdatedDate"))
    receipts, drafts, problems = [], [], []
    for task in doc.get("StockReceived") or []:
        task_id = str(task.get("TaskID") or "")
        task_status = str(task.get("Status") or "").upper()
        if task_status == "DRAFT":
            drafts.append(task_id)
            continue
        if task_status != "AUTHORISED":
            continue
        try:
            counts, days, warehouses = [], set(), set()
            for ln in task.get("Lines") or []:
                if _line(ln, "Received", "IsReceived") is False:
                    continue
                warehouse, bin_ = split_location(str(ln.get("Location") or ""))
                warehouses.add(warehouse)
                d = parse_date(_line(ln, "Date", "DateReceived"))
                if d:
                    days.add(d)
                counts.append(Count(
                    sku=str(ln.get("SKU") or "").strip().upper(), quantity=parse_quantity(ln.get("Quantity")),
                    bin=bin_, batch=str(_line(ln, "BatchSN", "Batch") or ""),
                    supplier_sku=str(ln.get("SupplierSKU") or "").strip().upper()))
            if not counts:
                raise BadReceipt("no received lines")
            if any(not c.sku for c in counts):
                raise BadReceipt("a line has no SKU")
            if not days:
                raise BadReceipt("no receiving date")
            receipts.append(Receipt(
                source=SOURCE, task_id=task_id, purchase_id=purchase_id, po_number=po,
                warehouse=" / ".join(sorted(w for w in warehouses if w)) or str(doc.get("Location") or ""),
                received_on=max(days), counts=tuple(counts), external_updated_at=updated))
        except (BadReceipt, ValueError) as e:
            problems.append(f"{task_id}: {e}")
    return Parsed(purchase_id, po, status, tuple(receipts), tuple(drafts), tuple(problems))


def stock_level(row: dict) -> StockLevel:
    q = lambda k: parse_quantity(row.get(k) if row.get(k) is not None else 0)  # noqa: E731
    return StockLevel(
        sku=str(row.get("SKU") or "").strip().upper(), location=str(row.get("Location") or ""),
        bin=str(row.get("Bin") or "").strip().upper(), on_hand=q("OnHand"), allocated=q("Allocated"),
        available=q("Available"), on_order=q("OnOrder"), in_transit=q("InTransit"))
