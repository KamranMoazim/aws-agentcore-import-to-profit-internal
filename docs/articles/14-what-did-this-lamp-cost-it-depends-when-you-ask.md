# What Did This Lamp Cost? It Depends When You Ask - Weighted Average Cost in Postgres, One Row Lock per SKU

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. The SQL ran on a local Postgres 16, the Lambdas with the database passed in, and the rules and queue only as CloudFormation assertions. Deploy day 14 on top of day 13, receive and match PO-1042, put the freight bill event on the bus, check the "What you should see" table against what you get, and take the screenshots marked Image.]

On November 24, 95 sage ceramic lamps arrived in Newark. Each one cost 31.79 USD, landed.

On December 12, 120 more arrived. Each of those cost 37.10.

On December 28, the freight bill for the first container came in. 285.00 USD more than we had estimated. By then, 90 lamps were gone.

So what did a lamp cost? On November 25, 31.79. On December 13, 35.90. After the bill, 35.95. And the 90 already sold? Some of that bill belongs to them, too.

This is day 14 of TrueMargin, a 30-day build of an importer's back office on AWS. Day 13 turned 5 missing lamps into a supplier credit. Today the lamps that did arrive get a cost.

## Three ways to cost the same lamps

Every importer has to pick a method. It decides when a cost reaches the P&L.

Here are the lamps. 95 in at 3,020.29. 60 sold. 120 in at 4,452.26. 30 sold. 125 left.

| Method | How a sale is costed | Cost of the 90 sold | 125 left are carried at |
| --- | --- | --- | --- |
| FIFO | The oldest lamps go first | 2,861.33 | 4,611.22 (36.89 each) |
| Weighted average | Pool value / pool units, at the sale | 2,984.65 | 4,487.90 (35.90 each) |
| Standard cost, 32.00 | A number set in advance | 2,880.00 | 4,000.00, plus 592.55 to a variance account |

Each row adds up to the same 7,472.55 that came in. The difference is timing.

FIFO needs you to know which lamp left first. For a lamp in a Shopify order, nobody knows or cares. A late freight bill then has to find which sales took which shipment's lamps.

Standard cost is a manufacturer's tool. You set a cost per unit for the year and send every difference to variance. A small importer whose factory price moves 5% between orders would be revising standards all year.

Weighted average keeps one pool per SKU. A receipt pulls the average towards its own cost, in proportion to its units. A sale leaves at the average and doesn't move it. IFRS (IAS 2) and US GAAP allow it. Day 19's margin code already assumed it. Today it becomes the stock's own number.

## What a lamp costs, landed

The 31.79 isn't the factory price. It's what it took to get the lamp to the shelf:

| Part | SHP-1042, 95 lamps | Where it comes from |
| --- | --- | --- |
| Goods | 2,090.00 | The match's payable: 95 at 22.00. The 5 missing are on the debit note |
| Freight | 284.12 | The container's 4,200.00 estimate, by volume. The lamps packed 3.857 of 57.017 m3 |
| Duty | 635.80 | Day 8's estimate for 9405.21.6000: 3.9% plus Section 301 at 25% |
| MPF and HMF | 10.37 | The entry's fees, by entered value |
| Total | 3,020.29 | 31.7925 each |

Day 10 will build the real landed cost engine. Today a small stand-in does the same sums with what exists. Every layer says, in words, which part is a stand-in.

Two of the four SKUs have a twist.

**The damaged oak tables.** 240 arrived, 3 damaged. Their share of the cost, 228.08, doesn't go into the average. It waits on the layer as quarantine until the insurance claim decides it. The 237 good ones carry 18,018.65, 76.03 each.

**The free throws.** Lin Home Textiles shipped 203 linen throws and invoiced 200, for 17,100.00 CNY. At 7.16 that's 2,388.27 USD. All 203 are on the shelf, so all 203 carry the cost of 200. The average is 14.15, not 14.36. Nobody paid for 3 throws. That's a real gain, and it shows up as a lower cost on every throw sold. Day 15's count will look at them again.

## The late bill

This is the part that makes inventory accounting hard.

A bill changes what one shipment cost. But that shipment's lamps are partly sold. Under weighted average, how many of SHP-1042's lamps are still on the shelf?

Not 95 minus 90. That's what a sold count gives you, and it's wrong once a second shipment arrives. The 30 lamps sold in December came out of a pool of 155, and 120 of those were from SHP-1057.

Under weighted average, every sale takes the same fraction of every lot in the pool. So a lot's units still on hand are its units times, for every sale since it arrived, on hand after over on hand before:

```
95 x (81/95) x (72/81) x (55/72) x (47/55) x (35/47)     60 sold, one lot in the pool
   x (149/155) x (138/149) x (129/138) x (125/129)      30 sold, two lots
= 95 x 35/95 x 125/155 = 875/31 = 28.23 lamps
```

The lamps' share of the 285.00 is 19.28. Of that, 28.23 / 95 stays on the shelf and the rest belongs to lamps already sold:

| Split | Weighted average | Count of sales since receipt |
| --- | --- | --- |
| Stays in stock (moves the average) | 5.73 | 1.01 |
| To 5010 Landed cost variance | 13.55 | 18.27 |

The two methods agree as long as the pool is one lot. A Hypothesis test checks that against day 19's code on hundreds of random cases. They disagree here, and weighted average is the one that matches how the sales were costed.

## What I built

![TrueMargin day 14](../diagrams/day14-inventory-at-weighted-average-cost.png)

```
Cin7 poll (day 11)        Receipt stored, source truemargin.receiving
  -> EventBridge rule     truemargin-wac-receipt: 2 retries in an hour, then an encrypted DLQ
  -> WAC Lambda           landed cost per SKU from the match, day 8's duty and the freight stand-in
       inventory.apply_movement      locks the SKU's row, moves the average, one transaction
Day 8's 7501, day 9's bill   Entry Summary Filed, Freight Billed, source truemargin
  -> EventBridge rule     truemargin-wac-true-up: same retries, same DLQ
  -> WAC Lambda           spreads the difference over the shipment's SKUs
       inventory.apply_true_up       shelf part into stock, sold part out for 5010
GET /inventory/{sku}/cost -> WAC API Lambda   the average, every layer version, the movements
```

New code:

- `db/migrations/V022__wac.sql`: `inventory.sku_cost`, `cost_movement`, `wac_layer` and `cost_true_up`, the two functions, their guards, and two views.
- `truemargin/inventory/wac.py`: the same rules in plain Python, plus FIFO and standard cost for the table above.
- `truemargin/inventory/landed_stub.py`: the landed cost stand-in until day 10.
- `db/wac_repo.py`: what to value, what to refuse, and who hears about it.
- `lambdas/wac/handler.py` and the rules, queue and route in `truemargin_stack/receiving.py`.

## How it works (follow the numbers)

1. The Cin7 poll stores a receipt and puts `Receipt stored` on the default bus.
2. A rule of the WAC Lambda's own sends it there. A failure is retried twice within an hour, then parked in the dead-letter queue.
3. The Lambda builds each SKU's landed cost and calls `inventory.apply_movement`. Postgres locks the SKU's row, adds the units and value, and writes the movement with the average before and after.
4. Later, a bill for the shipment lands: `Entry Summary Filed` from day 8, `Freight Billed` once day 9 sends it.
5. A second rule sends it to the same Lambda. It spreads the difference over the shipment's SKUs (freight by volume, duty by entered value) and calls `inventory.apply_true_up` for each lot.
6. A buyer asks what a lamp costs.
7. `GET /inventory/{sku}/cost`, IAM auth.
8. The API Lambda reads the average, every version of every lot, and the last 100 movements.

## The key code

### The lock is one line

```sql
CREATE FUNCTION inventory.lock_sku(p_sku text) RETURNS inventory.sku_cost LANGUAGE plpgsql AS $$
DECLARE
    c inventory.sku_cost;
BEGIN
    INSERT INTO inventory.sku_cost (sku) VALUES (p_sku) ON CONFLICT (sku) DO NOTHING;
    SELECT * INTO c FROM inventory.sku_cost WHERE sku = p_sku FOR UPDATE;
    RETURN c;
END;
$$;
```

Everything that moves stock calls this first. A second Lambda valuing the same SKU waits here until the first commits, then reads the new row. A different SKU never waits.

Without it, two Lambdas both read "35 lamps at 1,112.74", both add their receipt, and the second write wins. One receipt is gone, and nothing errors. A test does exactly that on a plain table and shows the lost receipt. The same race through `apply_movement`, with eight threads on eight connections, ends with every unit and every cent.

### A sale leaves at the average, or not at all

```sql
IF abs(p_units) > c.on_hand THEN
    RAISE EXCEPTION '%: issuing %, % on hand', p_sku, abs(p_units), c.on_hand USING ERRCODE = 'check_violation';
END IF;
cost := CASE WHEN abs(p_units) = c.on_hand THEN c.value_minor
             ELSE inventory.share_half_even(c.value_minor, abs(p_units), c.on_hand) END;
```

Half-even to the cent, once. The last unit takes whatever value is left, so no cent stays behind on an empty shelf. That's day 19's `margin.Pool.cost_of`, rule for rule. Hypothesis feeds the same random receipts, sales and count adjustments to the Python rules and to Postgres, and compares them cent for cent.

On December 29 a hotel orders 130 lamps. 125 are on hand:

```
LAMP-CER-SAGE: issuing 130, 125 on hand
```

Nothing moves, and an `inventory.oversold` exception goes to ops.

### Nobody edits the books around the function

```sql
-- sku_cost accepts an update only if it is version + 1 and a movement explains it
UPDATE inventory.sku_cost SET on_hand = on_hand + 10, version = version + 1 WHERE sku = 'LAMP-CER-SAGE';
-- ERROR: inventory.sku_cost LAMP-CER-SAGE: no movement explains version 2 (105 units, 302029 cents)
```

Movements are append-only and numbered per SKU. The view `inventory.wac_check` lists any SKU whose movements don't add up to its row. It should always be empty, and every test checks it is.

### The shelf part, as an exact fraction

```sql
FOR o IN SELECT on_hand_before, on_hand_after FROM inventory.cost_movement
         WHERE sku = ly.sku AND id > ly.receipt_movement_id AND units < 0 ORDER BY id LOOP
    num := num * o.on_hand_after;
    den := den * o.on_hand_before;
    ...
    g := gcd(num, den);
    num := div(num, g);
    den := div(den, g);
END LOOP;
```

875/31, not 28.2258. Then a largest-remainder split between shelf and sold, with day 19's tie rules, so the two parts always add up to the share. If nothing is on the shelf, it all goes to sold.

## The gotcha: a trigger that can't see generated columns

A true-up makes a new version of the lot and keeps the old one. A trigger makes sure an old version never changes, except to be marked superseded. My first version compared the rows like this:

```sql
IF to_jsonb(NEW) - 'is_current' - 'superseded_by' IS DISTINCT FROM to_jsonb(OLD) - 'is_current' - 'superseded_by' THEN
    RAISE EXCEPTION ...
```

It refused every legitimate supersede, though the row changed nothing but those two columns.

The layer has three generated columns: units accepted, landed total, and status. In a `BEFORE UPDATE` trigger, Postgres hasn't computed them yet. In `NEW` they are NULL. In `OLD` they have values. So the row always looked different.

The fix is to leave them out of the comparison. They are computed from columns the comparison does check, so nothing gets past.

## Testing it without AWS

1,607 tests now, 70 new:

- Pure rules (31 tests): receipts, sales, the last unit, refusals, adjustments. The lamp timeline step by step. The true-up split, ties, credits, an empty shelf. FIFO, average and standard on the same lamps. The landed cost stand-in for SHP-1057: LCL freight 841.10, and duty 801.11 checked against day 8's rate book. Hypothesis: every sale costs what `margin.Pool` says, a one-lot true-up matches `margin.true_up`, and the lots always add up to the shelf.
- On a real Postgres (31 tests): SHP-1042 valued from the match, day 8's estimate and the rates. Nothing valued before the match. Damaged oak and free throws. The planted second shipment, the hotel order, the freight bill, the duty bill, both bills final. Replays. Every guard. The same Hypothesis property against the SQL. Module 4's own pool fed the same lamps, agreeing at every step. Concurrency with threads and separate connections: eight receipts at once, twelve sales racing for 100 lamps (exactly ten get them), the second writer seen waiting on the lock in `pg_stat_activity`, and the lost update without the lock.
- Infra (8 tests): two rules with their patterns, retries and the dead-letter queue. The queue is encrypted, TLS only, and only those rules can write to it. Both Lambdas have the Data API and nothing else. The route is GET only, behind IAM.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
awscurl --service execute-api -X POST "$API_URL/matches/PO-1042"
awscurl --service execute-api "$API_URL/inventory/LAMP-CER-SAGE/cost"
aws events put-events --entries file://freight-billed.json
awscurl --service execute-api "$API_URL/inventory/LAMP-CER-SAGE/cost"
```

Days 11 to 13 come first: both POs received in the Cin7 Core trial and matched. `freight-billed.json` is one entry with source `truemargin`, detail-type `Freight Billed`, and the detail from `freight_bill` in `tests/fixtures/example/wac_lamps.json`.

What you should see:

| You try | What should happen |
| --- | --- |
| The poll stores PO-1042's receipt | `/aws/lambda/truemargin-wac` logs `"wac": "ok"` with two lots, oak and lamps |
| `GET /inventory/LAMP-CER-SAGE/cost` | `onHand` 95, `unitCost` 31.7925, one layer, status `estimated` |
| `GET /inventory/OAK-SIDE-NAT/cost` | `onHand` 237, `unitCost` 76.0281, the layer's quarantine 228.08 |
| The same receipt event again | `"replayed"`, no new movement |
| Put the freight bill on the bus | A true-up movement per SKU. Layer version 2 is current, version 1 kept |
| Put it again | `"replayed"`, nothing moves |
| `GET /inventory/NOPE/cost` | 404 |

[Image: wac-log.png - the WAC Lambda's log line for PO-1042 in CloudWatch]

[Image: lamp-cost.png - GET /inventory/LAMP-CER-SAGE/cost showing the average, the layer and the movements]

Cost: two Lambdas, two rules, one queue that should stay empty. A few Data API calls per receipt and per bill. Cents a month.

## Close

The lamp didn't have one cost. It had a cost when it arrived, a different one when cheaper and dearer lots mixed on the shelf, and another when the freight bill came in. Today every one of those is written down, with the reason, and the ones already sold get their share.

Tomorrow the warehouse counts the shelf. The books say 400 of one linen throw. The count says 398. Day 15 values the difference and asks who should look.

Which method does your business use for inventory, and did you choose it or inherit it?
