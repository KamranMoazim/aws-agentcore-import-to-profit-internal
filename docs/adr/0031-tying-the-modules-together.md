# 0031: Tying the six modules together

Status: accepted, 18 Dec 2026

## Context

Each module was built and tested on its own. Reading them side by side found places where one module's output never reached the next, or where two modules decided the same thing differently.

## Decisions

Kamran's calls (18 Dec 2026):

- **The buyer owns supplier invoice problems.** Day 5's rule engine (`truemargin/flags.py`) now takes every owner from day 21's taxonomy, so price, quantity, incoterm, HS code, payment terms and supplier mismatches go to the buyer. The two hard rules (bank details changed, an instruction inside a document) stay with the controller.
- **The clerk's approval limit stays at 2,500 USD** (`APPROVER_LIMIT_USD_MINOR`).

Fixed without a choice to make:

- **Three posting rules** (`truemargin/posting.py`). `Supplier Bill Paid` (day 26): Dr Accounts payable for the vendor, Cr Cash; it waits until the bill is on the books. `Supplier Credit Applied` (day 13): Dr Accounts payable on the PO the credit comes off, Cr Supplier claims on the short PO; it waits for the receipt that booked the claim and for that PO's payable. `Supplier Claim Rejected`: Dr Inventory, Cr Supplier claims. Day 26 now publishes paid bills under source `truemargin` with the vendor's ledger code (`V029` lets the payments role read the QuickBooks vendor map).
- **The broker's code on the 7501.** Day 8's `Entry Summary Filed` now carries `supplier_code` from the entry number's filer code (KCB), so the duty payable and its paid bill meet.
- **One path for a day 13 debit note.** Day 24 refuses to approve a `debit_note` resolution while the exception's day 13 note waits for its decision, or after it was rejected, or with another note's number. Decide the note on its own screen; approve here only by its number once it is approved there.
- **The decision hash covers the columns too** (`{v: 2, exceptionId, kind, actor, actorKind, evidence, body}`), so re-labelling an agent's proposal as a person's breaks the chain. Day 30's check computes the same thing independently.
- **Day 14's stock exceptions are in the taxonomy** (`inventory.receipt_changed`, `split_receipt`, `all_damaged`, `oversold`, `true_up_refused`), so they keep their owner, SLA and ways to close instead of falling into `unclassified`.
- **The month-end close** expects a released bill under its `Supplier Bill Paid` key.

## Still open

- Day 14 values stock with `landed_stub.py`, not day 10's costing runs. The two differ on purpose today (the stub uses the invoice less debit notes and splits damaged units into quarantine), so the switch needs a decision on which rule wins.
- Day 12 matching converts with its stub yuan rate, not day 18's ECB rates.
- `Supplier Refund Approved` has no posting rule: nothing should move until the refund arrives in the bank, and no event says that yet.
- Day 23's freight auto-resolution reads per-bill totals day 9 does not write (day 9 compares line by line).
- Smaller: the Terminal49 fixture dates fall after the receipt, day 28's comms agent spans are untagged, `document_reviewer` is not built, and day 30's close leaves title dates, free time and margins "not checked".
