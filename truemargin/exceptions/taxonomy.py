"""Day 21: the exception taxonomy, as data.

Every stage of the build can raise an exception. Each type says who owns it, how many business
hours that owner has to decide, how bad it is, what "resolved" means for it, and which of the
earlier days' checks raise it. A check code nobody mapped lands in `unclassified`, owned by ops,
so nothing a check finds can fall out of the inbox.

Owners are roles, not people:
  buyer       talks to factories: prices, quantities, document corrections
  ops         logistics and the warehouse: cartons, containers, receipts, stock
  ap_clerk    accounts payable: invoices, freight bills, variances inside their limit
  controller  money and compliance: duty, bank details, the ledger, anything over a limit

SLAs are in business hours (9:00 to 17:00 New York, Monday to Friday). They are set from what
the delay costs: a bank detail change has to be settled before the next payment run, a short
shipment has to be claimed before the 70% balance is paid against the bill of lading, a margin
movement can wait for the month-end review.
"""
from __future__ import annotations

from dataclasses import dataclass

ROLES = ("buyer", "ops", "ap_clerk", "controller")
SEVERITIES = ("high", "medium", "low")
STAGES = ("documents", "items", "logistics", "duty", "freight", "receiving", "matching", "inventory",
          "ledger", "fx", "sales", "accounting", "vendor", "other")

# Every resolution a person (or, inside limits, the system) can record, and the fields it needs.
RESOLUTIONS: dict[str, tuple[str, ...]] = {
    "corrected_value": ("field", "value"),                 # a person read the value off the page
    "supplier_reissued": ("document_ref",),                # the factory sent a corrected document
    "po_amended": ("po_number",),                          # we accept the supplier's version
    "accepted_variance": ("amount_minor", "currency"),     # within tolerance, or a person accepts it
    "debit_note": ("debit_note_ref", "amount_minor", "currency"),
    "booking_updated": ("booking_ref",),
    "mapping_confirmed": ("sku",),
    "verified_by_callback": ("called_number_source", "confirmed_by", "call_time"),
    "rejected_as_fraud": ("reported_to",),
    "duty_corrected": ("entry_number",),
    "accrual_trued_up": ("journal_ref",),
    "stock_adjusted": ("adjustment_ref",),
    "reposted": ("journal_ref",),
    "rate_recorded": ("rate_date",),
    "margin_explained": ("note",),
    "found_in_target": ("external_ref",),
    "retried": ("external_ref",),
    "duplicate": ("duplicate_of",),
    "no_action_needed": ("note",),
    "cleared_by_rematch": (),                              # day 12: a recount made the variance go away
    "cleared_by_recheck": (),                              # day 5: the latest documents no longer fail the check
}

# The `found_in_target`, `retried` pair is day 20's timeout recovery; `duplicate` and
# `no_action_needed` are dismissals, allowed only where the type lists them.


@dataclass(frozen=True)
class ExceptionType:
    code: str
    stage: str
    day: int                         # the build day whose code raises it
    title: str
    owner: str
    severity: str
    sla_hours: int                   # business hours from raised to decided
    resolved_means: str              # what has to be true before it can be closed
    resolutions: tuple[str, ...]
    sources: tuple[str, ...] = ()    # check codes from docs.document_check / docs.cross_check
    warnings_too: bool = False       # raise on warnings as well as errors

    @property
    def raised_by_checks(self) -> bool:
        return bool(self.sources)


_T = ExceptionType
TYPES: tuple[ExceptionType, ...] = (
    # ---- days 2 and 3: supplier documents -----------------------------------------------------
    _T("document_unreadable", "documents", 2, "A value on a document could not be read", "buyer", "medium", 8,
       "Every field a later step needs has a value a person confirmed against the page.",
       ("corrected_value", "supplier_reissued"),
       ("missing_field", "unreadable_amount", "unreadable_date", "unreadable_quantity", "unreadable_value",
        "low_confidence", "unknown_currency", "no_lines", "no_blueprint_match", "unknown_blueprint",
        "more_than_one_document_in_file", "extraction_failed", "document_error", "payment_terms_unreadable")),
    _T("document_not_matched", "documents", 2, "A document does not belong to a PO we issued", "buyer", "medium", 8,
       "The document is linked to the right PO and supplier, or the supplier withdrew it.",
       ("corrected_value", "supplier_reissued", "duplicate"),
       ("no_po_number", "po_not_found", "seller_not_po_supplier")),
    _T("duplicate_document", "documents", 2, "Same invoice or packing list number, different file", "ap_clerk", "medium",
       8, "One version is the document of record and the other is marked as its duplicate.",
       ("duplicate", "supplier_reissued"),
       ("duplicate_invoice_number", "duplicate_packing_list_number")),
    _T("invoice_vs_po", "documents", 2, "The invoice does not match the PO", "buyer", "high", 16,
       "Either the PO is amended to the agreed terms or the factory reissues the invoice. "
       "Nothing is paid against an invoice that differs from its PO.",
       ("po_amended", "supplier_reissued", "accepted_variance", "debit_note"),
       ("currency_differs", "incoterm_differs", "named_place_differs", "price_differs", "item_not_on_po",
        "over_shipped", "short_shipped", "po_line_not_invoiced", "deposit_differs", "total_differs")),
    _T("invoice_arithmetic", "documents", 2, "The invoice does not add up", "ap_clerk", "medium", 8,
       "The factory reissues the invoice; we never pay a figure we had to correct ourselves.",
       ("supplier_reissued",),
       ("line_arithmetic", "total_arithmetic", "deposit_balance")),
    _T("vendor_bank_change", "vendor", 2, "Bank details differ from the supplier's record", "controller", "high", 4,
       "The controller called the supplier on the number in our master data (never one in the email), "
       "recorded who confirmed, and a second person approved the new account. Until then every payment "
       "to the supplier is held.",
       ("verified_by_callback", "rejected_as_fraud"),
       ("bank_details_changed",), warnings_too=True),
    _T("packing_list_errors", "documents", 3, "The packing list contradicts itself", "ops", "medium", 16,
       "The factory confirms the real carton count and weights, and the forwarder has the corrected figures "
       "before the bill of lading is drafted.",
       ("supplier_reissued", "corrected_value", "no_action_needed"),
       ("carton_math", "carton_numbers", "carton_numbers_gap", "carton_numbers_overlap", "net_over_gross",
        "total_cartons", "total_quantity", "total_gross_weight", "total_net_weight", "total_volume",
        "volume_vs_carton_size", "marks_without_po", "pl_quantity_typo")),
    _T("invoice_vs_packing_list", "documents", 3, "Billed is not what was packed", "buyer", "high", 8,
       "The difference is claimed from the factory (debit note or reissued invoice) before the 70% "
       "balance is paid against the bill of lading.",
       ("debit_note", "supplier_reissued", "accepted_variance"),
       ("invoiced_vs_packed", "packed_not_invoiced", "not_packed", "pl_invoice_differs", "pl_po_differs",
        "pl_seller_differs")),
    _T("booking_vs_load", "logistics", 3, "The booking does not fit the cargo", "ops", "medium", 16,
       "The forwarder has confirmed a booking that matches the packing lists, or a bigger box.",
       ("booking_updated", "no_action_needed"),
       ("booked_packages_differ", "booked_weight_differs", "booked_volume_differs", "over_container_volume",
        "over_loadable_volume", "over_max_payload", "over_road_limit"), warnings_too=True),
    # ---- days 4 and 5 ------------------------------------------------------------------------
    _T("sku_match_needed", "items", 4, "A supplier item code has no confirmed SKU", "ops", "medium", 16,
       "A person confirmed the mapping once; from then on it is reused without asking.",
       ("mapping_confirmed",),
       # every line the matcher could not use, whatever the reason (master.item_match.usable is false)
       ("item_not_confirmed", "no_similar_sku", "only_other_variants", "pack_in_description",
        "unit_differs", "unknown_unit", "description_changed"), warnings_too=True),
    _T("payment_terms_changed", "documents", 5, "The invoice's payment terms differ from the PO", "buyer", "high", 8,
       "The PO's terms stand, or the PO is amended after the buyer agreed new terms with the factory.",
       ("po_amended", "supplier_reissued"),
       ("payment_terms_differs",)),
    _T("hts_code_missing", "documents", 5, "No HS code on an invoice line", "buyer", "medium", 16,
       "The line has an HS code the broker can file with, confirmed by the factory or the broker.",
       ("corrected_value", "supplier_reissued"),
       ("hs_code_missing",)),
    _T("instruction_in_document", "documents", 5, "A document carries instructions to an automated reader",
       "controller", "high", 4,
       "A person read the document, confirmed nothing acted on the text, and the supplier reissued it "
       "or it was rejected as fraud.",
       ("supplier_reissued", "rejected_as_fraud"),
       ("instruction_in_document",)),
    # ---- days 6 to 10: inbound logistics and landed cost ------------------------------------
    _T("tracking_failed", "logistics", 6, "The tracker can't follow a bill of lading", "ops", "medium", 8,
       "Tracking runs on the carrier's master B/L, or the forwarder confirmed where the container is.",
       ("corrected_value", "no_action_needed")),
    _T("milestone_overdue", "logistics", 6, "A container milestone is overdue", "ops", "medium", 8,
       "The milestone arrived, or the forwarder confirmed where the container is and the plan changed.",
       ("corrected_value", "no_action_needed")),
    _T("demurrage_incurred", "logistics", 6, "The container left the terminal after its last free day", "ops",
       "high", 8, "The charge is accrued and matched to the terminal's invoice, or disputed with a debit note.",
       ("accepted_variance", "debit_note")),
    _T("detention_incurred", "logistics", 6, "The empty came back after free time ended", "ops", "high", 8,
       "The charge is accrued and matched to the carrier's invoice, or disputed with a debit note.",
       ("accepted_variance", "debit_note")),
    # Day 7 raises this itself (db/delay_repo.py) when the ETA slips a day or more.
    _T("shipment_delayed", "logistics", 7, "The vessel will arrive later than planned", "ops", "medium", 8,
       "Customers with orders for the affected SKUs have been told, or the slip changes no order.",
       ("no_action_needed",)),
    _T("duty_vs_estimate", "duty", 8, "Duty on the entry differs from the estimate", "controller", "high", 16,
       "The controller checked the HTS line and rate date with the broker; a post-summary correction is "
       "filed if the entry was wrong. Never decided by the system (duty is a compliance matter).",
       ("duty_corrected", "accepted_variance")),
    # Day 8: the broker's 7501 as read by BDA (truemargin/duty/entry_summary.py, db/duty_repo.py).
    _T("entry_summary_unreadable", "duty", 8, "The broker's entry summary does not add up or can't be placed",
       "controller", "high", 16,
       "A person checked the 7501 against the page and with the broker; the broker files a corrected summary "
       "if the form was wrong. Nothing is booked from a form that doesn't add up.",
       ("corrected_value", "supplier_reissued", "duplicate"),
       ("bad_entry_number", "bad_hts_number", "duty_total_mismatch", "goods_number_count", "hmf_mismatch",
        "line_duty_mismatch", "no_entered_value", "no_line_number", "not_a_consumption_entry", "not_ad_valorem",
        "other_total_mismatch", "shipment_not_found", "total_mismatch", "value_total_mismatch",
        "duplicate_entry_number")),
    _T("freight_vs_accrual", "freight", 9, "The freight bill differs from what was accrued", "ap_clerk", "medium", 16,
       "The accrual is reversed and the bill posted; any charge nobody agreed to is disputed with the forwarder.",
       ("accrual_trued_up", "accepted_variance", "debit_note")),
    # Day 9: the forwarder's invoice as read by BDA (truemargin/freight/bill.py, db/freight_repo.py).
    _T("freight_bill_unreadable", "freight", 9, "The forwarder's bill does not add up or can't be placed", "ap_clerk",
       "medium", 8,
       "A person checked the bill against the page; the forwarder reissues a bill that doesn't add up. "
       "Nothing is booked from a bill we had to correct ourselves.",
       ("corrected_value", "supplier_reissued", "duplicate"),
       ("bill_line_mismatch", "bill_total_mismatch", "not_usd_bill", "unknown_charge", "bill_shipment_not_found",
        "duplicate_bill_ref")),
    # ---- days 11 to 15: receiving and inventory ---------------------------------------------
    # Day 11 raises these itself (db/receiving_repo.py), as receiving_<finding code>. Short-packed and
    # over-received units are recorded there and decided in day 12's matching (quantity_variance).
    _T("receiving_short_in_transit", "receiving", 11, "Units were packed but never arrived", "ops", "high", 8,
       "The count is confirmed by a second count or carton check, and the loss is claimed from the carrier "
       "or the cargo insurer.",
       ("corrected_value", "accepted_variance", "debit_note")),
    _T("receiving_damaged", "receiving", 11, "Units arrived damaged", "ops", "high", 8,
       "Photos and counts are recorded and the claim route (factory or cargo insurance) is chosen.",
       ("debit_note", "accepted_variance")),
    _T("receiving_not_on_asn", "receiving", 11, "Goods arrived that no packing list announced", "ops", "medium", 8,
       "The goods are tied to the right PO and SKU, or sent back.",
       ("corrected_value", "no_action_needed")),
    # Day 12 raises these itself (db/matching_repo.py) as "match.<kind>", one per PO line and kind, and
    # resolves them with `cleared_by_rematch` when a re-match finds the variance gone.
    _T("match.quantity_short", "matching", 12, "Billed but not received", "ap_clerk", "high", 16,
       "The factory credits the short units with a debit note before the balance is paid, or a recount finds them.",
       ("debit_note", "accepted_variance", "cleared_by_rematch")),
    _T("match.quantity_over", "matching", 12, "Received more than was invoiced", "ap_clerk", "medium", 16,
       "The factory invoices the extra units, or they are accepted unbilled.",
       ("supplier_reissued", "accepted_variance", "cleared_by_rematch")),
    _T("match.billed_over_order", "matching", 12, "Billed more than was ordered", "ap_clerk", "high", 16,
       "The PO is amended after the buyer agreed it, or the extra units are disputed with a debit note.",
       ("po_amended", "debit_note", "cleared_by_rematch")),
    _T("match.price", "matching", 12, "The invoiced price differs from the PO", "ap_clerk", "medium", 16,
       "Accepted inside tolerance, or the factory reissues or credits the difference.",
       ("accepted_variance", "debit_note", "supplier_reissued", "po_amended", "cleared_by_rematch")),
    _T("match.currency", "matching", 12, "Invoiced in another currency than the PO", "ap_clerk", "high", 8,
       "The factory reissues in the PO's currency, or the PO is amended after the buyer agreed it.",
       ("supplier_reissued", "po_amended", "cleared_by_rematch")),
    _T("match.not_on_po", "matching", 12, "Billed for an item that is not on the PO", "ap_clerk", "high", 16,
       "The PO is amended to include it, or the line is disputed with a debit note.",
       ("po_amended", "debit_note", "cleared_by_rematch")),
    _T("stock_difference", "inventory", 15, "Warehouse stock differs from the books", "ops", "medium", 24,
       "A recount confirms the difference and an adjustment is posted with its reason.",
       ("stock_adjusted", "no_action_needed")),
    # Day 14 raises these itself (db/wac_repo.py, lambdas/wac/handler.py) while valuing stock.
    _T("inventory.receipt_changed", "inventory", 14, "A receipt changed after its stock was valued", "ops", "medium",
       16, "The warehouse confirms the real count and the layer is adjusted with that reason.",
       ("stock_adjusted", "no_action_needed")),
    _T("inventory.split_receipt", "inventory", 14, "A second receipt of a SKU already valued", "ops", "medium", 16,
       "A person sets the landed cost per unit for the second receipt and the stock is adjusted.",
       ("stock_adjusted",)),
    _T("inventory.all_damaged", "inventory", 14, "Every unit received is damaged", "ops", "high", 8,
       "The damaged units are claimed from the supplier or carrier, or written off with a reason.",
       ("debit_note", "stock_adjusted")),
    _T("inventory.oversold", "inventory", 14, "A sale asks for more units than are on hand", "ops", "high", 8,
       "A recount or a missed receipt explains the gap and stock is adjusted, or the order waits.",
       ("stock_adjusted", "no_action_needed")),
    _T("inventory.true_up_refused", "inventory", 14, "A late cost could not be applied to stock", "controller",
       "high", 8, "The cause is fixed and the cost applied once, or booked to stock by a journal.",
       ("reposted", "stock_adjusted")),
    # ---- days 16 to 20: ledger and true profit -----------------------------------------------
    # Day 17 raises this itself (db/posting_repo.py) for an event that can never post.
    _T("posting_refused", "ledger", 17, "An event could not be posted to the ledger", "controller", "high", 8,
       "The cause is fixed and the entry posted once (same idempotency key), or reversed.",
       ("reposted",)),
    _T("fx_rate_missing", "fx", 18, "No exchange rate for a booking date", "ap_clerk", "medium", 8,
       "The ECB reference rate for the date (or the last business day before it) is stored and used.",
       ("rate_recorded",)),
    # Day 19 raises this itself (db/sales_repo.py) for a sale or cost layer it can't record.
    _T("sales_refused", "sales", 19, "A sale or a cost layer could not be recorded", "controller", "high", 8,
       "The cause is fixed and the event recorded once, so the order's margin rests on real stock and cost.",
       ("reposted", "corrected_value")),
    _T("margin_moved", "sales", 19, "Final margin moved from the estimate", "controller", "low", 40,
       "The movement is explained (which cost landed late) in the month-end margin review.",
       ("margin_explained",)),
    _T("sync_unconfirmed", "accounting", 20, "QuickBooks did not confirm a write", "ap_clerk", "high", 4,
       "The record is found in QuickBooks, or retried with the same request id and then found.",
       ("found_in_target", "retried")),
    # ---- the catch-all -----------------------------------------------------------------------
    _T("unclassified", "other", 21, "A check this taxonomy does not know yet", "ops", "medium", 16,
       "A person decided what it is; the check is then added to a type here.",
       ("no_action_needed", "corrected_value")),
)

BY_CODE: dict[str, ExceptionType] = {t.code: t for t in TYPES}
BY_SOURCE: dict[str, ExceptionType] = {s: t for t in TYPES for s in t.sources}

# Check codes that describe a state, not a problem. They never become exceptions.
NOT_EXCEPTIONS = frozenset({"waiting_for_packing_list"})

# Who takes over when an owner's SLA runs out.
ESCALATES_TO = {"buyer": "controller", "ops": "controller", "ap_clerk": "controller", "controller": "controller"}


# Day 5's rule engine (truemargin/flags.py) raises its own, finer type codes from the same checks.
# Each is decided as the type it falls under here: same SLA, same severity, same ways to close.
DAY5_TYPES = {
    "price_vs_po": "invoice_vs_po", "quantity_vs_po": "invoice_vs_po", "incoterm_changed": "invoice_vs_po",
    "hs_code_missing": "hts_code_missing", "bank_details_changed": "vendor_bank_change",
    "supplier_mismatch": "document_not_matched", "unknown_po": "document_not_matched",
    "duplicate_invoice": "duplicate_document", "unreadable_document": "document_unreadable",
    "packing_vs_invoice": "invoice_vs_packing_list", "packing_list_arithmetic": "packing_list_errors",
    "booking_differs": "booking_vs_load", "sku_unconfirmed": "sku_match_needed",
    "document_check": "unclassified",
}


def get(code: str) -> ExceptionType:
    return BY_CODE.get(code) or BY_CODE.get(DAY5_TYPES.get(code, ""), BY_CODE["unclassified"])


def for_check(check_code: str, severity: str = "error") -> ExceptionType | None:
    """The exception type a check raises, `unclassified` if nobody mapped it, None if it raises nothing.

    Errors always raise. Warnings are recorded on the document and raise an exception only for types
    where a warning still asks someone to act (a booking that does not fit, a changed bank account)."""
    if check_code in NOT_EXCEPTIONS:
        return None
    t = BY_SOURCE.get(check_code, BY_CODE["unclassified"])
    if severity != "error" and not t.warnings_too:
        return None
    return t


def missing_fields(resolution: str, details: dict) -> list[str]:
    """Fields the resolution needs that the details don't carry (empty strings count as missing)."""
    if resolution not in RESOLUTIONS:
        return [f"unknown resolution {resolution!r}"]
    return [f for f in RESOLUTIONS[resolution] if details.get(f) in (None, "")]
