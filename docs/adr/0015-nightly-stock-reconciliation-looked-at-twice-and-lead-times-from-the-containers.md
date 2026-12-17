# 0015: Nightly stock reconciliation looked at twice, and reorder points from the containers' lead times

Status: accepted, day 15

## Context

Day 11 stores what Harborview received. Day 14 values every unit TrueMargin thinks is on the shelf. Nothing yet asks whether the units are there, or when to order more.

Two questions, one day:

1. **Book against physical.** TrueMargin's book (`inventory.sku_cost`, moved only by receipts, sales and adjustments) and Cin7 Core's stock on hand (what Harborview's people scanned) should agree. When they do not, someone has to look, and the difference has to reach the books at cost.
2. **Reorder points.** Oakline's planner reorders when stock falls to "the quoted lead time times weekly sales". The quote is the factory's production time plus the forwarder's port-to-port transit. The containers say otherwise.

The running example, four nights at the end of November 2026, after SHP-1042 was received on 11-24:

| Night | What Harborview's count shows | What the book shows | What it is |
| --- | --- | --- | --- |
| 11-25 | THROW-LIN-130 398 in B-02 | 400 | 2 throws short (planted) |
| 11-25 | Oak side table 3 in QUARANTINE | 237 accepted, 3 damaged kept apart (day 14) | Not a difference |
| 11-26 | Oak 137 in Newark, 100 in Elizabeth overflow | 237 | A transfer between Harborview's two buildings |
| 11-26 | MIR-OAK-80, 2 in SAMPLES | No such SKU | Factory samples nobody set up (planted) |
| 11-27 | Lamps 81 (14 shipped on Black Friday) | 95: Shopify hears the next morning | Timing |
| 11-28 | Lamps 72 | 81 until the morning, then 72 | Timing |

Lead time for Foshan Lighting (FSLY), quoted at 75 days (45 production after deposit, 30 Yantian to Newark): the last five orders took 95, 109, 88, 93 and 84 days from PO to the last unit received. Every one was later than the quote.

## Options

**When a difference becomes an exception**

1. **On the first count.** Any difference tonight goes to ops tonight. The Black Friday lamps raise a false alarm every busy night: the warehouse ships at 4 PM and Shopify's fulfilment reaches TrueMargin the next morning.
2. **A tolerance.** Ignore differences under N units or N%. Hides the two throws (0.5%), which are real.
3. **Two looks.** Tonight's count is compared with tonight's book and differences stay *pending*. The next night, the same count is compared again with the book as of that business day, now that everything dated that day has arrived. A difference still there is *confirmed*; one that went away was timing (*cleared*). One day later, no false alarms, no tolerance.

**What is compared**

4. **Per location and bin.** The book has no bins. Every transfer would be two differences.
5. **Per SKU across Oakline's locations, damage bins apart.** The book's number against the sum of every location outside QUARANTINE/DAMAGED/DMG. Damaged units are compared with day 14's damaged count, not with the book. Locations are reported, not compared.

**Lead time**

6. **The quote.** Constant, no spread.
7. **Measured: PO date to the last receipt,** split into legs from day 6's container milestones (order to on board, on the water, port and customs, truck and put-away) where those dates exist and make sense.

**Reorder point**

8. **Lead time × average demand.** No safety stock.
9. **d·L + z·√(L·σd² + d²·σL²)** with measured d, σd, L and σL, z for a 95% cycle service level, and the order rounded to the factory's MOQ and carton.

## Decision

- **Options 3, 5, 7 and 9.**
- **Snapshot.** `integrations/cin7/stock.py` reads `ref/productavailability` once per location in `STOCK_LOCATIONS`, always filtered by location (Harborview runs one Cin7 account for all its clients). A row for another location or with no SKU is refused. The snapshot is stored once by content hash in `inventory.stock_snapshot` and `stock_snapshot_line`. Its business date is New York time, and before 06:00 counts as the previous day.
- **Book as of a day.** `inventory.book_as_of(date)` replays `inventory.cost_movement` by `moved_on`, so a sale recorded the next morning but dated the day it shipped counts on the right day.
- **Runs.** `inventory.stock_recon` (kind `first_look` or `confirm`) and `stock_recon_line` (status `matched`, `pending`, `cleared`, `difference`, `unknown_sku`). Both append-only through day 14's `inventory.refuse_change()`. A rerun adds a run; view `inventory.stock_recon_current` shows the latest per day and kind.
- **Exceptions.** A confirmed difference or unknown SKU is raised through day 21's `exceptions_repo.raise_exception` as `stock_difference` (stage inventory, owner ops, its SLA), keyed `stock:<SKU>:<business date first seen>`, with the difference valued at the book's average cost, half-even to the cent. While it is open, later nights link to it instead of raising another.
- **Recount.** `stock_repo.record_count(sku, counted, on, actor, note)` checks with day 21's lifecycle that the actor may resolve it, before anything moves. A difference goes to the book through day 14's `wac_repo.adjust` (ref `count:<SKU>:<date>`, out at the average, units found in at the average). The exception is resolved `stock_adjusted` with that ref, or dismissed `no_action_needed` when the recount agrees with the book. `inventory.stock_count` keeps every count.
- **Shrink and cycle counts.** Shrink per month at cost and as a percent of what was carried. ABC by annual usage value (A up to 80% of the running total, counted monthly; B to 95%, quarterly; C twice a year), staggered over 13 weeks. A SKU with an open difference is counted in week one.
- **Lead times.** `stock_repo.observations(supplier, as_of)` takes TrueMargin's received POs (order date to the last current receipt, milestones from `logistics.milestone_event`) and the planner's spreadsheet backfill in `inventory.lead_time_history`. Legs are kept only when order ≤ loaded ≤ discharged ≤ out ≤ received. The total is always kept.
- **Demand.** 13 weeks from Shopify sales where module 4 has them, else the backfill in `inventory.demand_week`. Stockout weeks are left out; weeks over twice the median are flagged as spikes.
- **Policy.** `inventory.reorder_policy` per SKU: supplier, quoted days with its source, service level, review period, MOQ, units per carton.
- **AWS.** Lambda `truemargin-stock-recon` (300 s), EventBridge Scheduler `cron(30 23 * * ? *)` in America/New_York with its own role (invoke this Lambda, send to its DLQ, nothing else), 2 retries within 2 hours, then `truemargin-stock-recon-dlq` (SQS-managed encryption, TLS only, 14 days). It reads day 11's Cin7 secret and does nothing while the secret holds `REPLACE_ME`. `truemargin-stock-recon-api` (30 s, Data API only) serves `GET /inventory/reconciliation/{date}` and `GET /inventory/{sku}/reorder?asOf=`, IAM auth.

## The running example

Reconciliation:

| Line | First look | Second look | Exception |
| --- | --- | --- | --- |
| THROW-LIN-130, 398 against 400 | pending (11-25) | difference (11-26) | `stock:THROW-LIN-130:2026-11-25`, 22.73 USD, ops |
| Oak, 3 in QUARANTINE | matched, quarantine 3 = 3 | matched | none |
| Oak, 137 + 100 across two buildings | matched | matched | none |
| MIR-OAK-80, 2 in SAMPLES | pending (11-26) | unknown_sku (11-27) | `stock:MIR-OAK-80:2026-11-26`, no value |
| Lamps 81 against 95 | pending (11-27) | cleared (11-28): 81 = 81 | none |

Ops recounts B-02 on 11-30 and finds 398. The adjustment takes 2 throws out at 11.3644, 22.73 USD, and resolves the exception. November's shrink is 22.73 USD on 27,726.10 carried, 0.08%; for THROW-LIN-130, 0.50%.

Reorder points on 2026-11-28 (95% service level, 28-day review):

| SKU | Demand / week | Quoted lead | Measured lead | ROP by quote | ROP measured | Position | Suggestion |
| --- | --- | --- | --- | --- | --- | --- | --- |
| LAMP-CER-SAGE | 11.62 | 75 | 93.8 ± 9.5 | 139 | 187 | 72 | order 165 |
| OAK-SIDE-NAT | 16.77 | 75 | 93.8 ± 9.5 | 198 | 268 | 237 | order 100 (MOQ) |
| THROW-LIN-130 | 28.85, lumpy | 65 | 84.8 ± 8.4 | 338 | 447 | 398 | order 200 (MOQ) |
| THROW-LIN-150 | 12.00 (3 stockout weeks out) | 65 | 84.8 ± 8.4 | 122 | 172 | 203 | none |

The oak is the case the day is about: by the quote, 237 is fine; by the containers, it is 31 short of the point. With the 3 stockout weeks counted as zeros the T150 point would be 149, not 172.

The measured legs for Foshan: order to on board 56.5 days (the quote says 45 after deposit), on the water 33.0, port and customs 4.2, truck and put-away 2.5. The overrun is mostly before the box is loaded.

## Consequences

- A difference reaches ops one day after the count. That is the price of no false alarms; a count that matters sooner (a hotel order against the last units) still goes to a person by phone.
- Day 6's recorded Terminal49 events for SHP-1042's container are dated after Harborview received it (loaded 11-03, discharged 12-04, out 12-10; received 11-24). The code refuses those legs for PO-1042, keeps its 84-day total, and says so in the reorder view. Module 2 should fix the fixture dates; until then Foshan's legs come from the 4 backfilled orders.
- Day 21's seed fixture uses another throw SKU (`THR-LIN-130-OAT`, 396 counted). Left as it is; module 5 owns it.
- Not in this day: transfers as records (only reported per location), stock in transit between buildings, several suppliers per SKU, forecasting (a known promotion is planned by hand), container fill across SKUs.
- **Fixtures not captured live.** The three Cin7 stock recordings were written by hand in the shape of day 11's recording, and say so in their `_note`. No Cin7 account was created.
- **To run against the Cin7 trial:** with a trial account you already have, `python3 scripts/live_cin7.py --location "Harborview 3PL - Newark" --record /tmp/cin7` reads stock on hand for one location and writes the exchanges in the same shape as `tests/fixtures/cin7/`. To run in AWS, deploy with `npx aws-cdk@2 deploy --all` in a sandbox account you already have, put the trial's account id and key in `truemargin/cin7-core`, and invoke `truemargin-stock-recon` once (`aws lambda invoke --function-name truemargin-stock-recon --payload '{"source":"manual"}' out.json`); look for `"stockRecon": "ok"` in its log group, then `awscurl --service execute-api https://<api>/inventory/reconciliation/<date>`.
- **Not run live.** Everything ran against a local Postgres 16, the Lambda with Cin7 replayed and the database passed in, the schedule and queue only as CloudFormation assertions. Nothing was deployed.
- `cdk synth` and the test suite (1,809 tests) pass.
