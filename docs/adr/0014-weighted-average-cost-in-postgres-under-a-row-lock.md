# 0014: Weighted average cost in Postgres, one row lock per SKU, layers kept for the audit

Status: accepted, day 14

## Context

Day 11 stored what arrived. Day 12 matched it to the invoice. Nothing yet says what a unit on the shelf cost. Day 19's margin needs it at the moment of each sale, and day 15's count needs it to value a difference.

The running example's lamps make the question concrete. SHP-1042 brought 95 ceramic lamps (LAMP-CER-SAGE) on 2026-11-24 at a landed cost of 3,020.29 USD, 31.7925 each. 60 sold. Then a second, smaller Foshan order (PO-1051, planted for this day) came LCL as SHP-1057: 120 lamps at 4,452.26, 37.1022 each. The factory raised the price 5%, and LCL freight costs more per unit than a share of a full container. 30 more sold. Then Bluewater's final freight bill for SHP-1042 arrived: 4,485.00, not the 4,200.00 estimate. The lamps' share of the 285.00 is 19.28, and most of those lamps are gone.

Three ways to cost the stock:

| Method | What a sale costs | For these lamps (90 sold, 125 left) | Fits a small importer? |
| --- | --- | --- | --- |
| FIFO | The oldest layer's cost first | COGS 2,861.33, stock 4,611.22 (36.8898) | Needs layers matched to sales. A late freight bill has to find which sales took which layer |
| Weighted average | Pool value / pool units, at the time of the sale | COGS 2,984.65, stock 4,487.90 (35.9032) | One pool per SKU, no matching of sales to receipts. A late bill moves the pool |
| Standard cost (32.00) | A number set in advance; every difference to a variance account | COGS 2,880.00, stock 4,000.00, 592.55 to variance | Needs someone to set and revise standards. Built for manufacturers with stable costs |

All three add up to the 7,472.55 that came in. They differ in when the cost reaches the P&L. IFRS (IAS 2) and US GAAP (ASC 330) allow FIFO and weighted average; LIFO is US GAAP only and not considered. Day 19 already chose weighted average (`margin.Pool`, ADR 0019). This day makes it the stock's own number.

What has to hold:

1. The average is updated in the same transaction as the movement that changes it. Two Lambdas valuing two receipts of the same SKU at the same moment must not lose one.
2. A late bill changes what a receipt cost. The part for units still on the shelf stays in stock; the part for units already sold goes to 5010 Landed cost variance. That split must be the same rule as day 19's.
3. Every number can be explained later: which receipt, which estimate, which bill.

## Options

**Where the average is computed**

1. **In the Lambda.** Read the SKU's row, compute, write. Two Lambdas both read 35 units at 1,112.74, both write theirs, one receipt is gone. Optimistic locking (`WHERE version = :v`, retry) works but puts the retry loop in every caller.
2. **In Postgres, in one function, under `SELECT ... FOR UPDATE` on the SKU's row.** The second caller waits for the first to commit, then reads the new row. Callers go through the Data API; one call, one transaction.
3. **Serializable isolation.** Correct, but a conflict is an error the caller retries, the same loop as option 1.

**What a layer is**

4. **No layers.** WAC needs none to cost a sale. But a true-up has to know what one receipt cost and how much of it is still on the shelf.
5. **A layer per receipt per SKU, versioned.** What it cost (goods, freight, duty, fees), its status (estimated or final), its basis in words. A true-up writes a new version; the old one stays.

**How much of a layer is still on the shelf**

6. **Units received minus units sold since the receipt** (day 19's `margin.true_up`). Right when the pool is one layer. With two layers it gives every sale after SHP-1042 to SHP-1042, though under WAC each sale took a slice of the whole pool.
7. **Proportional.** Each sale takes the same fraction of every layer in the pool: a layer's units still on hand are its units times, for every outflow since, on hand after over on hand before. Kept as an exact fraction.

**The landed cost**

8. **Wait for day 10's landed cost engine.** Nothing valued until then.
9. **A stand-in that does what day 10 will, with today's inputs,** marked to be replaced.

## Decision

- **Option 2.** `inventory.apply_movement(sku, kind, ref, units, value, moved_on, by, shipment_ref, layer_key)` (receipt, issue, adjustment) and `inventory.apply_true_up(layer_key, ref, share, moved_on, by)`, in `db/migrations/V022__wac.sql`. Both start with `inventory.lock_sku`: insert the SKU's `inventory.sku_cost` row if missing, then `SELECT ... FOR UPDATE`. Different SKUs never wait for each other. A true-up locks its shipment's SKUs in SKU order, so two true-ups cannot deadlock.
- **The rules.** A receipt adds units and value. An issue leaves at value × units / on hand, rounded half-even to the cent once; the last unit takes what is left. That is `margin.Pool.cost_of` exactly. An issue beyond on hand is refused (`check_violation`), never a negative stock. The same rules are in `truemargin/inventory/wac.py` for tests and for the article; Hypothesis feeds both the same movements and compares them cent for cent.
- **The chain.** `inventory.cost_movement` is append-only and numbered per SKU (`version`), with the before and after of each movement and the average to 4 places. A trigger on `sku_cost` accepts an update only if it is version + 1 and matches a movement's after. A writer that skips the function is refused. View `inventory.wac_check` lists any SKU whose movements do not add up to its row; it should always be empty.
- **Idempotent.** `(kind, ref, sku)` is unique. The same event again returns the first movement; the same key with other numbers is refused.
- **Option 5.** `inventory.wac_layer`, one per receipt per SKU, key `SHP-1042:LAMP-CER-SAGE:<Cin7 task id>`. Only `is_current` and `superseded_by` ever change on a row; a trigger refuses anything else. `inventory.cost_true_up` records each bill once with its split, and a CHECK that stock + sold + quarantine = variance.
- **Option 7.** `apply_true_up` computes the layer's units still on hand as an exact fraction (numerator and denominator in `numeric`, reduced by gcd), splits the share by largest remainder with day 19's tie rules, and refuses a credit bigger than the stock's value. On hand zero: all of it to the sold side. With one layer this gives exactly `margin.true_up`'s split (a Hypothesis test checks it). With the lamps it does not: 5.73 to stock and 13.55 to sold, where `margin.true_up` would say 1.01 and 18.27. Under WAC, 30 of the 90 lamps sold after SHP-1042 came out of a pool that was mostly SHP-1057's lamps.
- **Only accepted units are valued.** The 3 damaged oak side tables' share (228.08) is kept on the layer as `quarantine_minor` and stays out of the average until the insurance or carrier claim decides it. A true-up splits the same way.
- **Option 9.** `truemargin/inventory/landed_stub.py`. Goods are the match's payable amount (the invoice less what the debit note claims back), in yuan converted at the ECB rate on the invoice date. Freight is a fixed rate table (40HC 4,200.00; LCL 135.00 per CBM + 185.00) spread by packed volume. Duty is day 8's departure estimate per SKU; MPF and HMF by entered value. Every layer's `basis` says which part is a stand-in. Day 10 replaces the file.
- **Events.** Lambda `truemargin-wac` (60 s) gets two rules of its own: `truemargin-wac-receipt` on `Receipt stored` (source `truemargin.receiving`) values the PO's receipts once the match has a payable; `truemargin-wac-true-up` on `Freight Billed` and `Entry Summary Filed` (source `truemargin`) trues up the shipment's layers. Both: 2 retries within an hour, then `truemargin-wac-dlq` (SQS-managed encryption, TLS only, 14 days, writable only by those two rules). A missing input (no match yet, no rate) is raised so EventBridge retries; a refusal (a credit the stock cannot take) goes to `ops.exception` for the controller and is not retried.
- **Read API.** `GET /inventory/{sku}/cost` (IAM auth), Lambda `truemargin-wac-api` (30 s): the average, every layer version, the last 100 movements. Both Lambdas have the Data API grant and nothing else.

## The running example

| Step | Lamps on hand | Value | Average |
| --- | --- | --- | --- |
| SHP-1042 received, 95 lamps | 95 | 3,020.29 | 31.7925 |
| 60 sold, 2026-11-27 to 12-08 | 35 | 1,112.74 | 31.7926 |
| SHP-1057 received, 120 lamps at 4,452.26 | 155 | 5,565.00 | 35.9032 |
| 30 sold, 12-14 to 12-23 | 125 | 4,487.90 | 35.9032 |
| Bluewater's bill, lamps' share 19.28: 5.73 to stock | 125 | 4,493.63 | 35.9490 |
| A hotel orders 130 | refused: issuing 130, 125 on hand | | |

The other SKUs of SHP-1042: oak 237 accepted at 18,018.65 (76.0281), 228.08 in quarantine; THROW-LIN-130 400 at 4,545.76 (11.3644); THROW-LIN-150 203 at 2,872.63 (14.1509). Lin Home Textiles shipped 203 throws and invoiced 200 (17,100.00 CNY, 2,388.27 USD at 7.16): the 3 extra cost nothing, so all 203 carry the 200's cost and the average is 14.1509, not 14.3632. Day 15's count will see them.

## Module 4's pool

Module 4 keeps its own pool for margins, `sales.stock_movement`, fed by `Goods Received` layers and Shopify orders. Day 14 does not edit it. Until it switches, a test feeds both pools the same lamps and checks they carry the same value at every step. The switch, when module 4 makes it:

1. `sales_repo.record_order` calls `inventory.apply_movement(sku, 'issue', order_id, units, 0, ...)` in its transaction and takes the cost from the returned movement, in place of `pool().take()` and its own insert.
2. `sales_repo.record_layers` stops inserting receipts: `truemargin-wac` already valued them from `Receipt stored`.
3. `sales_repo.true_up` reads `inventory.cost_true_up` (to stock, to sold) for the bill in place of calling `margin.true_up`, and gives the sold part to order lines by units as now.
4. `sales_repo.pool` reads `inventory.sku_cost`. `sales.stock_movement` stays as history.

Module 4's fixture values the lamps at its own stand-in (2,974.30, received 2026-12-02). Once both read one pool, that difference goes away.

## Consequences

- Every write to stock is a Data API call that may wait for a lock. A SKU's movements are serialized; with a few hundred orders a day the wait should be milliseconds; it was not measured in AWS.
- One receipt per SKU per shipment is valued automatically. A second receipt of the same SKU in a shipment, a receipt that changed after it was valued, and a SKU received all damaged go to ops as exceptions (`inventory.split_receipt`, `inventory.receipt_changed`, `inventory.all_damaged`). So do a sale beyond stock (`inventory.oversold`) and a true-up the stock cannot take (`inventory.true_up_refused`, for the controller). These types are not in day 21's taxonomy yet; module 5 should add them.
- Freight is a stand-in rate until day 9 stores quotes and accruals; day 10's engine replaces `landed_stub.py`. Nothing in AWS sends `Freight Billed` yet (day 9 will); `Entry Summary Filed` comes from day 8.
- Day 15 adjusts counts with `apply_movement(..., 'adjustment', ...)`: out at the average, in at a value given.
- **Not run live.** The functions ran against a local Postgres 16, the Lambdas with the database passed in, the rules and queue only as CloudFormation assertions. No event reached a rule and nothing was deployed.
- **To run against the sandbox:** deploy with `npx aws-cdk@2 deploy --all` in a sandbox account you already have (nothing here creates one). After the day 11 poll and day 12 match for PO-1042, the `Receipt stored` event values it: look for `"wac": "ok"` in `/aws/lambda/truemargin-wac`. Then `awscurl --service execute-api https://<api>/inventory/LAMP-CER-SAGE/cost`. To try a true-up, put a `Freight Billed` event on the default bus with `aws events put-events` (source `truemargin`, the detail in `tests/fixtures/example/wac_lamps.json`) and read the cost again.
- `cdk synth` and the test suite (1,607 tests) pass.
