# truemargin.inventory

Days 11 and 14. Pure Python, no AWS imports.

- `stock.py` (day 11): stock on hand as the warehouse system reports it. Day 15 holds it
  against TrueMargin's own stock.
- `wac.py` (day 14): weighted average cost. Receipts, issues (half-even to the cent, the last
  unit takes the rest, never beyond on hand), adjustments, and the true-up split between a
  lot's units still on the shelf and those already sold. The same rules run in Postgres
  (`inventory.apply_movement`, `inventory.apply_true_up` in `db/migrations/V022__wac.sql`)
  under a row lock per SKU; tests compare the two cent for cent and with day 19's
  `margin.Pool` and `margin.true_up`. Also FIFO and standard cost, for comparison only.
- `landed_stub.py`: **stand-in for day 10.** Landed cost per SKU from the match's payable
  (yuan at the ECB rate on the invoice date), a fixed freight rate table spread by volume,
  day 8's duty estimate, and MPF and HMF by entered value. Damaged units' share goes to
  quarantine, not into the average. Every result says which part is a stand-in.

Stubs waiting for other days:

| Needs | From | Until then |
| --- | --- | --- |
| Landed cost per unit | day 10 | `landed_stub.estimate`; replace it with day 10's landed cost unit and delete the file |
| Freight quotes and accruals | day 9 | `landed_stub.FCL_PER_CONTAINER`, `LCL_PER_CBM`; nothing sends `Freight Billed` yet |
| Exception types `inventory.*` | day 21's taxonomy (module 5) | raised as unclassified: `inventory.oversold`, `receipt_changed`, `split_receipt`, `all_damaged`, `true_up_refused` |
| Module 4's pool on `apply_movement` | module 4 | `sales.stock_movement` kept; a test checks both pools agree (ADR 0014 lists the switch) |
| Count differences | day 15 | `wac_repo.adjust` and the `adjustment` kind are ready; nothing calls them yet |
