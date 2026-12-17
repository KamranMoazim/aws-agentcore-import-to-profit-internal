# truemargin.matching

Day 12. Pure Python, no AWS imports. The SQL that gathers the three documents and stores the
results is in `db/matching_repo.py`.

- `tolerance.py`: the decision-rights limits as data (quantity: under 2% of the line and
  under 200 USD, fewer than 3 quantity variances from the supplier in 90 days; price: under
  1% and under 50 USD a line), and `judge_quantity` / `judge_price`. "Under" is strict and
  decided on the exact fraction.
- `rates.py`: **stub for day 18.** A `RateProvider` interface and `STUB_RATES`, a fixed 7.1250
  CNY per USD, used only to check the dollar limits on yuan lines. Day 18 replaces it with
  the day's ECB reference rate from `master.fx_rate`.
- `engine.py`: `match_line` for one PO line (three-way or two-way), `not_on_po` for a billed
  item nobody ordered, and `inputs_hash`, the fingerprint that makes a re-run a no-op.

Line statuses: `matched`, `partial`, `awaiting_receipt`, `awaiting_invoice`, `short`, `over`,
`price_variance`, `billed_over_order`, `not_on_po`. Variance kinds: `quantity_short`,
`quantity_over`, `billed_over_order`, `price`, `currency`, `not_on_po`. Outside tolerance:
an `ops.exception` of type `match.<kind>`, owned by `ap_clerk`, keyed
`match:{po}:{line}:{kind}`. The variance key `{po}:{line}:{kind}` stays the same across
re-runs (day 13 drafts the lamp debit note from `PO-1042:2:quantity_short`).

Stubs and limits waiting for other days:

| Needs | From | Until then |
| --- | --- | --- |
| USD rate for the dollar limits | day 18 | `rates.STUB_RATES`, 7.1250 CNY per USD |
| Supplier item to SKU | day 4 (in) | confirmed `master.sku_mapping` first, then the day 11 stub `receiving/sku_map.py` |
| `ops.exception` statuses | day 5 | `open`; a variance gone after a re-match sets `resolved` with `clearedByMatch` in the evidence |
| A match when an invoice arrives after the goods | day 21 | the next receipt event, or `POST /matches/{poNumber}` |
| Two PO lines with the same supplier item | later | the first line takes all the billing and both lines see the same count; ADR 0012 says so |

## Day 13: the debit note

The SQL is in `db/claims_repo.py`; the workflow's Lambdas are `lambdas/debit_note` (the
system: draft, wait, escalate, settle) and `lambdas/debit_note_api` (a person: decide).

- `liability.py`: `split(invoiced, packed, received, damaged, incoterm)` divides a short by
  cause. Billed but never packed (the packing list says so) is the factory's under any
  Incoterm; packed but not counted in is a loss in transit, ours under E/F/C terms (insurer
  or carrier), the seller's under D terms. No packing list: `unproven`, nobody is claimed.
- `insurance.py`: ICC A/B/C as data, 110% of CIF rounded up, the excess, and the carrier's
  3-day notice and 1-year suit dates. Used to explain, not yet to file a claim.
- `debit_note.py`: statuses (`draft`, `pending_decision`, `approved`, `rejected`, `applied`)
  and their forward-only transitions, `DN-YYYY-NNNN` numbers, the decision rules (a person's
  IAM ARN, never the drafter or a system role; a rejection needs 10+ characters of reason),
  the reason paragraph and the amount in words.
- `debit_note_pdf.py` on `truemargin/pdf.py`: a one-page A4 note, the same bytes every time.
  `truemargin/pdf.py` is a small PDF writer of our own because the Lambda bundle carries no
  third-party packages and reportlab needs Pillow (ADR 0013).
- `credit.py`: the supplier credit ledger as pure code (raised, applied, refunded; never
  overdrawn, never applied twice). The database enforces the same in a trigger.

Stubs and limits waiting for other days:

| Needs | From | Until then |
| --- | --- | --- |
| A shared approval table | day 24 (module 5) | the task token is on `matching.debit_note.task_token` |
| The exception inbox | day 21 | `GET/POST /debit-notes/...`, IAM auth |
| Ledger rules for the three new events | module 4 | events are sent; nothing posts them yet (ADR 0013 has the entries) |
| Paying a PO net of its credits | day 26 | `matching.po_payable`; `apply_credit` for a credit that waited |
| Filing an insurance or carrier claim | later | `insurance.py` explains; the exception goes to `ops` |
