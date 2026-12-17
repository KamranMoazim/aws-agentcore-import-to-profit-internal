# Your Lead Time Is What the Containers Say, Not the Factory - Stock Reconciliation and Reorder Points on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. The SQL ran on a local Postgres 16, the Lambda with Cin7 replayed from hand-written recordings and the database passed in, and the schedule and queue only as CloudFormation assertions. Deploy day 15 on top of day 14, fill the Cin7 secret with a trial account you already have, invoke the reconciliation once, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Foshan Lighting quotes 75 days: 45 to make the lamps after the deposit lands, 30 on the water from Yantian to Newark.

Their last five orders took 95, 109, 88, 93 and 84 days from purchase order to the last lamp on the shelf in New Jersey.

Not one of the five arrived within 75 days.

This is day 15 of TrueMargin, a 30-day build of an importer's back office on AWS. Day 11 stored what the warehouse received. Day 14 valued every unit on the shelf. Today two questions: are the units actually there, and when do we order more?

## Book stock and physical stock

TrueMargin keeps a **book**: units on hand per SKU, moved only by receipts, sales and adjustments, each at a cost. Harborview, the 3PL in Newark, keeps its own count in Cin7 Core: what its people scanned, per SKU, location and bin.

They should agree. Here is why they often don't, and what each case needs:

| Cause | Looks like | What to do |
| --- | --- | --- |
| Shrink: theft, breakage, a mispick shipped to the wrong customer | Shelf below book, and it stays | Recount, then write it off at cost |
| Damaged units in a quarantine bin | Shelf above book | Nothing. Day 14 keeps their cost apart until the claim settles |
| A transfer between two buildings | One location down, another up | Nothing. The total didn't move |
| Timing: shipped today, reported tomorrow | Shelf below book for one night | Nothing. It clears itself |
| A SKU nobody set up (samples, a substitute) | Units the book has never heard of | Set it up or send it back |

**Shrink** is the first row, measured as a percent of the inventory it came out of. The number matters less than whether you know it.

**Cycle counts** replace the once-a-year count that closes the warehouse for a weekend. You count a few SKUs every week, the valuable ones more often. ABC by annual usage value (units sold a year times their average cost) is the usual split:

| Class | Share of annual value | Counted |
| --- | --- | --- |
| A | the SKUs that make up the first 80% | every month |
| B | the next 15% | every quarter |
| C | the rest | twice a year |

For Oakline, the oak side table alone is 59.52% of the value. It and the lamps are A, the 130 cm throw is B, the 150 cm throw C.

## Reorder points

The reorder point is the stock level at which an order has to go out so it lands before the shelf is empty, most of the time:

```
reorder point = d x L + z x sqrt(L x sd_d^2 + d^2 x sd_L^2)
```

`d` is daily demand, `L` the lead time in days, `sd_d` and `sd_L` their standard deviations, `z` how sure you want to be (1.6449 for 95%: the order lands in time in 95 of 100 cycles).

The first term is what sells while you wait. The second is safety stock, and it has two parts: demand moving while you wait, and the wait itself moving. For goods that cross an ocean, the second part is usually the bigger.

A planner who uses the factory's quote gets it wrong twice. `L` is too short, and `sd_L` is zero, because a quote never varies.

So what is the real lead time? Not production. Everything from the day the buyer decides to the day the units can be sold:

| Leg | Foshan, measured | What happens there |
| --- | --- | --- |
| Order to on board | 56.5 days | Deposit wire, production, inspection, waiting for a booking |
| On the water | 33.0 | Yantian to Newark, with port calls |
| Port and customs | 4.2 | Discharge, customs release, terminal pickup |
| Truck and put-away | 2.5 | Drayage, receiving in passes |

The legs come from day 6's container milestones. The quote said 45 for the first leg. The overrun is almost all before the box is loaded. The longest order, 109 days, ran into Chinese New Year.

Three things the formula assumes, and where they break:

- **Demand is steady.** An influencer week sells 61 throws against a usual 24. Those weeks are flagged, and a known promotion is planned on its own.
- **A week with zero sales was a week nobody wanted it.** Not if the shelf was empty. Stockout weeks are left out: they measured the shelf, not the customers.
- **The order can be any size.** Factories have minimum order quantities and pack in cartons. The suggestion is rounded up to both.

## What I built

![TrueMargin day 15](../diagrams/day15-stock-reconciliation-and-reorder-points.png)

```
EventBridge Scheduler              23:30 New York, every night, 2 retries, then an encrypted DLQ
  -> Stock recon Lambda
       Secrets Manager             day 11's Cin7 credentials, read on every run
       Cin7 Core                   GET ref/productavailability, one location at a time
       Aurora                      the count stored once by content hash
                                   first look: tonight's count against tonight's book
                                   second look: last night's count against the book caught up
                                   still different: a stock_difference exception for ops
API Gateway (IAM)
  -> Stock API Lambda              GET /inventory/reconciliation/{date}
                                   GET /inventory/{sku}/reorder?asOf=
```

New code:

- `truemargin/inventory/reconcile.py`: book against count, the two looks, shrink, ABC classes and a 13-week count plan.
- `truemargin/inventory/lead_time.py`: measured lead time per order, and its legs when the milestone dates make sense.
- `truemargin/inventory/reorder.py`: demand from weekly sales, the reorder point, and a suggestion rounded to MOQ and carton.
- `integrations/cin7/stock.py`: stock on hand per location, a content hash, and the business date of a count.
- `db/migrations/V023__stock_reconciliation.sql`: snapshots, runs and their lines (append-only), counts, reorder policies, the planner's lead time and demand history, and `inventory.book_as_of(date)`.
- `db/stock_repo.py`, `lambdas/stock_recon/`, and the schedule, queue, Lambdas and routes in `truemargin_stack/receiving.py`.

## How it works (follow the numbers)

1. At 23:30 New York time the schedule starts the reconciliation. The time zone is part of the schedule, so it stays at 23:30 through daylight saving.
2. The Lambda reads the Cin7 credentials. Until the secret holds real values, it does nothing.
3. It reads stock on hand for each of Oakline's locations at Harborview, always filtered by location: Harborview runs one Cin7 account for all its clients.
4. It stores the count once, by content hash, under its business date. It compares the count with tonight's book. Differences stay *pending*.
5. It compares last night's count again, with the book as of last night. Everything dated that day has now arrived. A difference still there goes to ops as an exception, valued at the average cost. One that went away is marked *cleared*.
6. A person asks.
7. The API shows both looks, the locations, the count plan and the month's shrink, or a SKU's reorder point with its working.

Four nights in the running example, after SHP-1042 was received on November 24:

| Night | The count says | First look | Next night's look | Exception |
| --- | --- | --- | --- | --- |
| 11-25 | 398 throws (130 cm), book 400 | pending | difference | 2 short, 22.73 USD, to ops |
| 11-25 | 3 oak tables in QUARANTINE | matched, 3 = 3 damaged | matched | none |
| 11-26 | Oak: 137 in Newark, 100 in Elizabeth | matched | matched | none |
| 11-26 | MIR-OAK-80, 2 in SAMPLES | pending | unknown_sku | to ops, no value |
| 11-27 | Lamps 81, book 95 | pending | cleared, 81 = 81 | none |

On 11-30 ops recounts bin B-02, finds 398, and records it. Two throws leave the book at 11.3644 each, 22.73 USD, and the exception closes with the adjustment's reference. November's shrink: 22.73 on 27,726.10 carried, 0.08%. For the 130 cm throw, 0.50%.

## The key code

### Two looks, not a tolerance

```python
def first_look(line: Line) -> str:
    return MATCHED if line.difference == 0 and line.known else PENDING


def confirm(line: Line, earlier: str | None) -> str:
    """The second look at a count, with the book caught up. `earlier` is its first look's status."""
    if line.difference == 0 and line.known:
        return CLEARED if earlier == PENDING else MATCHED
    return DIFFERENCE if line.known else UNKNOWN
```

The first look never raises anything. On Black Friday Harborview shipped 14 lamps at 4 PM. Shopify told TrueMargin the next morning. A first-look alarm would page someone every busy night, and after a week of that nobody reads them.

A tolerance ("ignore under 1%") would have hidden the two throws, which is exactly 0.5%.

### The book as of a day

The second look needs the book as it stood at the end of the counted day, including sales recorded the next morning but dated that day:

```sql
CREATE FUNCTION inventory.book_as_of(p_date date)
RETURNS TABLE (sku text, on_hand integer, value_minor bigint) LANGUAGE sql STABLE AS $$
    SELECT c.sku,
           (c.on_hand - coalesce(sum(m.units) FILTER (WHERE m.moved_on > p_date), 0))::integer,
           (c.value_minor - coalesce(sum(m.value_minor) FILTER (WHERE m.moved_on > p_date), 0))::bigint
    FROM inventory.sku_cost c LEFT JOIN inventory.cost_movement m ON m.sku = c.sku
```

Day 14's movements are append-only and carry the business date (`moved_on`) apart from when they were written. That separation is what makes this one query possible.

### Damage bins are counted apart

```python
for s in levels:
    if is_damage_bin(s.bin):
        quarantine[s.sku] = quarantine.get(s.sku, 0) + s.on_hand
        continue
    counted[s.sku] = counted.get(s.sku, 0) + s.on_hand
```

The 3 damaged oak tables are on Harborview's shelf but not in the book's sellable stock. Compared naively, they are 3 over every night until the claim settles.

### One exception per difference, not one a night

```python
def _raise(db: Executor, line: Line, day: date, snapshot_id: int, by: str) -> int:
    """Link to the SKU's open stock exception if there is one, otherwise raise a new one."""
    got = _open_exception(db, line.sku)
    if got:
        return int(got["id"])
```

The throws are still 2 short on nights two, three and four. Every run's line points at the same exception, keyed by the night it was first seen. Day 21's queue gives it to ops with its SLA.

### The reorder point

```python
def reorder_point(d: Demand, lead_days: Decimal, lead_sd: Decimal, z: Decimal) -> ReorderPoint:
    if lead_days <= 0 or lead_sd < 0:
        raise ValueError("lead time must be positive")
    during = d.per_day * lead_days
    safety = z * (lead_days * d.sd_day ** 2 + d.per_day ** 2 * lead_sd ** 2).sqrt()
    return ReorderPoint(lead_days, lead_sd, z, during, safety)


def from_quote(d: Demand, quoted_days: int, z: Decimal) -> ReorderPoint:
    """What the planner gets from the quote: the quoted days, as if they never varied."""
    return reorder_point(d, Decimal(quoted_days), Decimal(0), z)
```

Decimal all the way, like every number in TrueMargin. The API returns both, measured and quoted, so the planner sees what the quote costs.

On November 28, 95% service level, 28-day review:

| SKU | Sells a week | Lead time, quoted | Lead time, measured | Point by quote | Point measured | On hand + on order | Suggestion |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Lamp | 11.62 | 75 | 93.8, sd 9.5 | 139 | 187 | 72 | order 165 |
| Oak side table | 16.77 | 75 | 93.8, sd 9.5 | 198 | 268 | 237 | order 100 |
| Throw 130 cm | 28.85, 2 spike weeks | 65 | 84.8, sd 8.4 | 338 | 447 | 398 | order 200 |
| Throw 150 cm | 12.00, 3 stockout weeks out | 65 | 84.8, sd 8.4 | 122 | 172 | 203 | none |

The oak is the row that matters. By the quote, 237 tables is comfortable. By the containers, it is 31 below the point, and the next order takes about 94 days to arrive.

The lamp order is 162 to reach the order-up-to level of 234, rounded to 165 for cartons of 5. The oak needs 99 and the factory's minimum is 100. If the 150 cm throw's empty weeks had counted as zeros, its point would be 149, not 172.

## The gotcha: the milestones arrived after the box was unpacked

The lead time for PO-1042 comes from TrueMargin's own tables: ordered 2026-09-01, last lamp received 2026-11-24, 84 days. Its legs should come from day 6's container milestones for the same box.

Those milestones say the container was loaded on November 3, discharged on December 4, and left the terminal on December 10. That is 16 days after Harborview had received it.

The fixture for day 6 and the fixture for day 11 were written separately, and nothing had held one against the other. The truck-and-put-away leg would be minus 16 days.

Averaged in with the four older orders, Foshan's last leg becomes minus 1.2 days, and every other leg shifts with it. A negative number is easy to spot. A leg that is wrong but positive is not, so the rule can't depend on the result looking odd.

A leg is kept only when the dates run in order:

```python
chain = (self.ordered_on, *stops, self.received_on)
if any(b < a for a, b in zip(chain, chain[1:])):
    return "milestone dates disagree with the order and receipt dates"
```

The 84-day total is still used: the PO date and the receipt date are TrueMargin's own facts. The reorder view says "legs not used for PO-1042", and Foshan's legs come from the four older orders. Module 2 will fix the fixture's dates.

## Testing it without AWS

1,809 tests now, 83 new:

- Pure rules and the Lambda (40 tests): damage bins, transfers, unknown SKUs, both looks, the throws valued at 22.73. ABC and the count plan. Lead times, the milestone gotcha, the reorder points in the table. The handler with fake secrets and a fake database: nothing happens until the secret is filled, the key never reaches the log, bad dates are 400, an unknown SKU 404. Hypothesis: a difference is never valued above its units at the average, ABC always runs A, B, C, a suggestion is always at least the MOQ, in whole cartons, and reaches the order-up-to level, and a wider lead time spread never lowers the point.
- Cin7 contract (7 tests): one call per location in order, through the real client and replayed recordings; a row from another client's location is refused, and so is a row with no SKU.
- On a real Postgres (27 tests): the four nights above, the recount through day 14's average cost and day 21's lifecycle (a clerk can't post it, and nothing moves when refused), a recount that agrees dismisses the exception, units found come in at the average, shrink, the reorder views, an open PO counting toward the position, Shopify weeks replacing the spreadsheet.
- Infra (9 tests): the cron and its time zone, retries and the queue. The schedule's role can invoke this Lambda and write to its queue, nothing else. The reconciliation can read the database and the Cin7 secret; the API only the database. Both routes behind IAM.

The Cin7 stock recordings follow the documented `ref/productavailability` shape, written by hand for the running example. They weren't captured from a live account.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
aws secretsmanager put-secret-value --secret-id truemargin/cin7-core --secret-string file://cin7.json
aws lambda invoke --function-name truemargin-stock-recon --payload '{"source":"manual"}' --cli-binary-format raw-in-base64-out out.json
awscurl --service execute-api "$API_URL/inventory/reconciliation/2026-11-28"
awscurl --service execute-api "$API_URL/inventory/LAMP-CER-SAGE/reorder?asOf=2026-11-28"
```

`cin7.json` holds your trial's `account_id` and `application_key`. To see what your trial returns first, `python3 scripts/live_cin7.py --location "Harborview 3PL - Newark" --record /tmp/cin7` reads stock on hand for one location and writes it in the same shape as the test recordings.

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke before filling the secret | `{"status": "not_configured"}`, nothing stored |
| Invoke with the secret filled | `"stockRecon": "ok"` in `/aws/lambda/truemargin-stock-recon`, a snapshot `stored` |
| Invoke again the same night | `replayed`: the same count isn't stored twice |
| Move 2 units out of a bin in the trial, wait for the next night's run | A `stock_difference` exception for ops, valued at the average |
| `GET /inventory/{sku}/reorder` | Measured and quoted lead times, both points, the suggestion and its notes |
| `GET /inventory/reconciliation/2026-01-01` | 404 |

[Image: recon-log.png - the reconciliation Lambda's log line in CloudWatch]

[Image: reorder-lamp.png - GET /inventory/LAMP-CER-SAGE/reorder showing measured against quoted]

Cost: one Lambda run a night, a few Cin7 calls, a queue that should stay empty, and read calls when someone asks. Cents a month.

## Close

The factory's quote is a promise about one leg. The containers recorded every leg, every time, and they disagree with the quote by 19 days on average. Today the reorder point listens to the containers, and the nightly count tells ops about the two missing throws without paging anyone over Black Friday.

Tomorrow module 4 starts: the ledger. The 22.73 of missing throws is a journal entry, and so is everything else that happened to this container.

Where does your reorder point's lead time come from: the supplier's quote, or your own receipts?
