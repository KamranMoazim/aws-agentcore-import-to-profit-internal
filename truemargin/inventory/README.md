# truemargin.inventory

Days 11, 14 and 15. Pure Python, no AWS imports.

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
- `reconcile.py` (day 15): the book against Cin7's count. Damage bins counted apart, locations
  reported not compared, unknown SKUs kept. Two looks: tonight's count stays *pending*; the
  previous count is looked at again once the book has caught up, and only what is still
  different becomes a `stock_difference` exception. Shrink rate, ABC classes by annual usage
  value and a 13-week cycle-count plan (an open difference is counted in week one).
- `lead_time.py` (day 15): measured lead time per PO (order date to last receipt) and its legs
  from the container milestones, kept only when the dates run in order and end by the receipt.
- `reorder.py` (day 15): demand from weekly sales (stockout weeks left out, spikes flagged), the
  reorder point d x L + z x sqrt(L sd_d^2 + d^2 sd_L^2), and an order rounded to MOQ and cartons.
  `db/stock_repo.py` feeds it from TrueMargin's POs, receipts, milestones and Shopify sales,
  plus the spreadsheet backfill in `inventory.lead_time_history` and `inventory.demand_week`.

Stubs waiting for other days:

| Needs | From | Until then |
| --- | --- | --- |
| Landed cost per unit | day 10 | `landed_stub.estimate`; replace it with day 10's landed cost unit and delete the file |
| Freight quotes and accruals | day 9 | `landed_stub.FCL_PER_CONTAINER`, `LCL_PER_CBM`; nothing sends `Freight Billed` yet |
| Exception types `inventory.*` | day 21's taxonomy (module 5) | raised as unclassified: `inventory.oversold`, `receipt_changed`, `split_receipt`, `all_damaged`, `true_up_refused` |
| Module 4's pool on `apply_movement` | module 4 | `sales.stock_movement` kept; a test checks both pools agree (ADR 0014 lists the switch) |
| Count differences | day 15 | done: `stock_repo.record_count` adjusts through `wac_repo.adjust` (ref `count:SKU:date`) |
| Transfers between warehouses | later | Cin7 locations are reported per SKU; no transfer record or in-transit stock between them |
| Several suppliers per SKU | later | `inventory.reorder_policy` has one supplier per SKU |
| Demand forecast | later | the reorder point uses the last 13 weeks as they were; a known promotion is not planned |
