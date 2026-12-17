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
