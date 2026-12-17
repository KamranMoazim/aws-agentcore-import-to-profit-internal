# The Profit You Reported Before the Freight Bill Arrived - Margin per Shopify Order and a Landed Cost True-Up on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 19, connect a Shopify dev store or replay the December events, check the "What you should see" table, and take the screenshots marked Image. Prices, the payment fee and the label costs in this article are stand-ins.]

On Dec 6, Oakline sold two oak side tables and a lamp on Shopify. The order report said $144.32 of contribution margin, 35.9%.

That number was built on an estimate. The container's freight was accrued at $4,200.00 when it left Shenzhen. Bluewater Freight's final bill came on Dec 28: $4,485.00.

By then four orders had shipped. Every one of them was reported on a cost that was $285.00 short across the container.

You can't send the customers a new invoice. You can still know what the orders really made, and get next month's numbers right.

This is day 19 of TrueMargin, a 30-day build of an importer's back office on AWS. Day 17 put the $285.00 on Inventory. Today: the margin per order, at sale and final, and where that $285.00 actually belongs.

## What an order really made

Contribution margin is what one order leaves after the costs that come with it:

| Line | #1001 | Where it comes from |
| --- | ---: | --- |
| Product sales | $447.00 | 2 x $189.00 + $69.00 |
| Discounts | -$44.70 | WELCOME10, spread on the lines by Shopify |
| Shipping charged | $0.00 | free shipping |
| **Net revenue** | **$402.30** | what the customer paid, before tax |
| COGS at landed cost | -$186.51 | the weighted average for each SKU, that day |
| Outbound label | -$59.50 | stand-in: $24.00 a table, $11.50 a lamp |
| Payment fee | -$11.97 | stand-in: 2.9% + $0.30 |
| **Contribution margin** | **$144.32** | 35.9% |

Three things are deliberately not in it:

- **Sales tax.** Shopify collects it, Oakline remits it. It was never Oakline's money, so it is neither revenue nor cost. The $35.70 tax on #1001 is ignored.
- **Ad spend.** Real, but it belongs to a campaign, not an order. Spreading it per order is a later report.
- **Overheads.** Rent and salaries don't change with one more order. That's what "contribution" means.

The COGS line is the one that moves. It's the landed cost, and landed cost includes freight and duty that are estimates until the last bill comes in.

## Where the $285.00 belongs

When the bill arrives, the goods are already in the warehouse, so day 17 posts the difference to Inventory: Dr 1310 $285.00, Cr 2000. But not all of those goods are still there. There are three ways to deal with it:

| Option | What happens | What's wrong with it |
| --- | --- | --- |
| All to COGS | This month's profit takes $285.00 | Charges units still on the shelf to December |
| All to Inventory | The average rises for future sales | Units already sold never carry their share |
| **Split it** | Sold units' share to COGS, the rest stays in stock | Nothing: this is the one |

The split, for SHP-1042:

- **Across SKUs, the way freight was spread:** by volume. The oak tables take 49.44 of 57.017 m³, so $247.12 of it.
- **Per SKU, sold vs on hand, by units:** 3 of 240 oak tables are sold, so $3.09 goes to COGS and $244.03 stays in stock.
- **Across the order lines that sold them:** $2.06 to #1001's two tables, $1.03 to #1003's one.

All four SKUs together: 11 of 935 units sold, $4.02 to 5010 Landed cost variance, $280.98 stays in Inventory. $4.02 + $280.98 = $285.00, and the database won't store a split that doesn't add up.

| Order | Sold | At sale | Final | Moved |
| --- | --- | ---: | ---: | ---: |
| #1001 | Dec 6 | $144.32 estimated | $142.06 | -$2.26 |
| #1002 | Dec 9 | $70.15 estimated | $70.08 | -$0.07 |
| #1003 | Dec 14 | $137.00 estimated | $135.92 | -$1.08 |
| #1004 | Dec 19 | $80.96 estimated | $11.35 | -$69.61 |
| #1005 | Dec 30 | $114.62 final | $114.62 | $0.00 |

#1004 moved for another reason: one of its three lamps arrived chipped and was refunded on Dec 22. The $69.00 comes off revenue, the lamp's cost doesn't come back, and Shopify keeps the payment fee. The refund is a version of its own, before the true-up adds $0.61.

#1005 was sold two days after the bill, so it was final at sale. Its oak table cost $78.63, not $77.60: the $244.03 that stayed in stock raised the average.

A few dollars on a $285.00 bill. The mechanism is the same when the bill is a $3,000 demurrage charge or a duty reassessment, and then it decides whether a SKU made money.

## What I built

![TrueMargin day 19](../diagrams/day19-profit-before-the-freight-bill.png)

- **`truemargin/margin.py`**: contribution margin, weighted average COGS, the three-level split, and the journal entries. Pure Python, no AWS.
- **`integrations/shopify_events/`**: reads Shopify webhooks as EventBridge delivers them.
- **Migration V013**: the `sales` schema: orders and lines, `order_margin` (append-only, versioned), refunds, the true-up per bill, per SKU and per order line, and stock per SKU.
- **The sales Lambda** on its own SQS queue, fed by the Shopify partner event bus and the default bus.

## How it works (follow the numbers)

1. Shopify sends `orders/create` and `refunds/create` to an EventBridge partner event source in Oakline's account.
2. A rule on that partner bus sends just those two topics to the `truemargin-sales` queue.
3. When Bluewater's bill event arrives on the default bus, the posting Lambda from day 17 books it.
4. The $285.00 lands on Inventory for SHP-1042.
5. The receipt and bill events also go to the sales queue.
6. The sales Lambda takes one message at a time, under the same lock as posting.
7. An order gets its COGS at the average of that moment, an estimated margin and a sale entry. A bill gets the true-up: the sold share to 5010, a final margin for each order that sold the shipment's units.
8. The owner compares margin at sale and final, order by order.

## The key code

### Shopify on EventBridge

There's no webhook URL and no HMAC to check. Shopify delivers to a partner event source, and the event looks like this:

```json
{
  "source": "aws.partner/shopify.com/7654321/truemargin-dev",
  "detail-type": "shopifyWebhook",
  "detail": {
    "metadata": {"X-Shopify-Topic": "orders/create", "X-Shopify-Shop-Domain": "truemargin-dev.myshopify.com"},
    "payload": {"id": 6210001001, "name": "#1001", "line_items": ["..."]}
  }
}
```

The stack creates the bus for it, named after the source, only when you tell it the source exists:

```python
source_name = self.node.try_get_context("shopify_event_source")
if source_name:
    self.shopify_bus = events.CfnEventBus(self, "ShopifyBus", name=source_name,
                                          event_source_name=source_name)
    events.CfnRule(
        self, "ShopifyOrdersRule", name="truemargin-shopify-sales", event_bus_name=self.shopify_bus.ref,
        event_pattern={"source": [{"prefix": shopify.PARTNER_PREFIX}], "detail-type": [shopify.DETAIL_TYPE],
                       "detail": {"metadata": {"X-Shopify-Topic": list(shopify.TOPICS)}}},
        targets=[events.CfnRule.TargetProperty(id="SalesQueue", arn=self.sales_queue.queue_arn)])
```

Shopify can deliver the same webhook twice. Orders are keyed by Shopify's order id, refunds by refund id, so the second one changes nothing.

### The split, at three levels

Each level is a largest-remainder allocation, so each one adds up to the cent:

```python
shares = allocate(variance, weight)                     # by volume for freight, by value for duty
for ly in sorted(layers, key=lambda x: x.sku):
    share = shares.get(ly.sku, Money(0, variance.currency))
    lines = sold_by_sku.get(ly.sku, [])
    sold_units = min(ly.units, sum(s.units for s in lines))
    on_hand = ly.units - sold_units
    parts = allocate(share, {"sold": sold_units, "on_hand": on_hand}) if share.minor else {}
    to_cogs = parts.get("sold", Money(0, variance.currency))
    if to_cogs.minor:
        per_line.update(allocate(to_cogs, {line_key(s.order_id, s.line_id): s.units for s in lines}))
```

A Hypothesis test throws random variances, positive and negative, at random shipments and checks that every level ties.

### The margin you reported stays

A true-up never edits the estimate. It adds a version:

```python
return replace(m, version=m.version + 1, kind=kind or m.kind, cause=cause, reason=reason,
               variance=m.variance + (variance or usd(0)), refunds=m.refunds + (refunds or usd(0)))
```

The table refuses UPDATE and DELETE, and checks that the contribution equals its parts. A view puts version 1 next to the latest one.

## The gotcha: which bill made a margin final?

My first version marked a margin "final" when any freight bill had been trued up for the order's SKUs. #1001 went final after the freight bill. Then I asked: what if the entry summary had come after the freight bill? Duty would still be an estimate, and the margin would say final.

"Final" isn't a property of a bill. It's a property of the shipment: nothing still estimated. The books already know that. An accrual for freight (2100) or duty (2110) with a balance for the shipment means something is still an estimate:

```python
return all(ledger_repo.balance(tx, acct, shipment_ref=s).minor == 0 for s in shipments for acct in ACCRUALS)
```

So a margin is final when every shipment that stocked its SKUs has both accruals at zero. For SHP-1042, the entry summary cleared duty on Nov 27 and Bluewater's bill cleared freight on Dec 28. #1005, sold after both, is final at sale. A partial freight bill (`final: false`) leaves 2100 open, and the margins stay estimated.

## Testing it without AWS

There's no Shopify store behind this build. The webhook events in `tests/fixtures/shopify/` are built from the documented EventBridge and webhook shapes on shopify.dev. Five orders, one refund, made-up prices and tax.

The landed cost per SKU is a stand-in too. Days 10 and 14 (landed cost per unit, WAC layers) aren't built yet, so the receipt event carries the cost per SKU, and the sales Lambda refuses layers that don't add up to the $29,848.45 the receipt put into Inventory.

The database tests run the whole month against Postgres 16, through both Lambdas, in the order the events arrive:

- the four orders before the bill show both margins, #1005 shows one
- the split ties to the $285.00 the bill posted, $4.02 is on 5010
- stock per SKU adds up to the Inventory account, and the books balance
- redelivering every event, and a second delivery of #1001 with another webhook id, changes nothing
- a refund before its order, an order before its stock, and a true-up before its bill all wait in the queue
- layers that don't tie, and selling 96 lamps when 95 are on hand, go to a person
- test orders are left out unless the stack says otherwise

The whole suite has 876 tests.

## Deploy and see it working

Without a store, replay the December events. Book the shipment up to the receipt first, then the orders, then the bill, then the last order:

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
jq '.[:7]' tests/fixtures/ledger/put_events_shp_1042.json > before-bill.json
jq '.[7:]' tests/fixtures/ledger/put_events_shp_1042.json > bill.json
aws events put-events --entries file://before-bill.json
python3 scripts/replay_shopify.py --upto 5
aws events put-events --entries file://bill.json
python3 scripts/replay_shopify.py --only 6
```

Give each step a minute. The rates from day 18 need to be loaded first, as in that article.

With a Shopify dev store: in your app's `shopify.app.toml`, subscribe `orders/create` and `refunds/create` with the URI `arn:aws:events:us-east-1::event-source/aws.partner/shopify.com/<APP-ID>/truemargin-dev`, and deploy the app. The event source shows up in the EventBridge console under Partner event sources. Then:

```bash
npx cdk deploy --all -c shopify_event_source=aws.partner/shopify.com/<APP-ID>/truemargin-dev -c shopify_accept_test_orders=true
```

Dev store orders paid with the test gateway have `test: true`. They're left out unless `shopify_accept_test_orders` is set.

In the RDS query editor:

```sql
SELECT name, at_sale_kind, at_sale_minor, now_kind, now_minor, moved_minor FROM sales.order_margin_compare;
SELECT * FROM sales.true_up;
```

What you should see:

| You try | What should happen |
| --- | --- |
| `order_margin_compare` after the replay | #1001 `estimated 14432`, now `final 14206`; #1005 `final 11462` both times |
| `sales.true_up` | `variance_minor 28500`, `to_cogs_minor 402`, `to_inventory_minor 28098`, `costs_final true` |
| `GET /trial-balance` | `balanced: true`; 5010 `4.02`; 4020 `69.00`; 1310 equals the sum of `sales.stock_movement` |
| The replay again | No new rows anywhere |
| `UPDATE sales.order_margin SET reason = 'x'` | Refused: "keeps every version" |
| A test order from the dev store, without the context flag | Logged as skipped, no row |

[Image: margin-compare.png - order_margin_compare with at sale and final side by side]

[Image: true-up.png - the true-up row and its per-SKU split]

[Image: shopify-partner-source.png - the Shopify partner event source in the EventBridge console]

Cost: one SQS message and one short Lambda run per order, refund, receipt and bill. Shopify's events count as partner events on EventBridge, billed per million like custom events. A few thousand orders a month stays well under a dollar.

## Close

The $144.32 Oakline reported for #1001 on Dec 6 is still in the table. Next to it is $142.06, with the bill that changed it.

Tomorrow: those entries go to QuickBooks. The call times out. Did the journal post?

When a freight bill lands after the goods have sold, where does the difference go in your books?
