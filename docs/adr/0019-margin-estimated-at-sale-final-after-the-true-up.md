# 0019: Margin per order estimated at sale, made final by a true-up that splits each landed cost variance between units sold and units on hand

Status: accepted, day 19

## Context

SHP-1042 was received on Dec 2, 2026 and put $29,848.45 into Inventory (1310). That figure has the freight estimate in it: $4,200.00 accrued at departure. The duty was already final (the entry summary was filed on Nov 27). Shopify sells the goods from Dec 6. Bluewater Freight's final bill, BWF-INV-26-4471 for $4,485.00, arrives on Dec 28, and day 17 posts the $285.00 over the estimate to Inventory, because the goods are in the warehouse.

By then four orders have been sold and reported at a margin built on the estimate. Three questions:

- **What margin do we report at sale?** The cost isn't final yet, and won't be for weeks.
- **Where does a variance go once some units are gone?** Not all of it is still in the warehouse.
- **How does someone see that the margin moved, and why?**

## Options

For the variance:

1. **All of it to COGS** in the month the bill arrives. Simple, but it charges the units still on the shelf to this month's profit and leaves next month's sales understated.
2. **All of it to Inventory.** The average rises for future sales, and the units already sold never carry their share: their margin stays overstated forever.
3. **Split it** by units: the share of units already sold goes to COGS (5010 Landed cost variance), the rest stays in Inventory and raises the average.

For the margin record:

1. **Overwrite** the order's margin when costs change. The reported number disappears.
2. **Version it**: the estimate at sale stays, and each true-up or refund adds a version with its reason.

## Decision

Option 3 for the variance, versioned margins.

- **Estimated margin at sale.** `truemargin.margin` computes contribution margin per order: product sales minus discounts minus refunds plus shipping charged, minus COGS, landed cost variance, outbound label and payment fee. COGS uses the SKU's weighted average landed cost at that moment (`Pool.cost_of`, half-even, the last unit takes what is left). The version is `estimated` while any shipment that stocked the order's SKUs still has a freight or duty accrual (2100 or 2110) open, and `final` when none does.
- **The sale entry.** Dr 1100 Shopify payouts receivable (what the customer paid, before tax), Dr 4010 discounts, Cr 4000 product sales, Cr 4100 shipping charged; and per SKU Dr 5000, Cr 1310 at the average. Payment fees and labels stay margin-only until the payout and the carrier bill are read: they post then, not twice.
- **The true-up.** When a Freight Billed or Entry Summary Filed event for a received shipment has posted, the sales Lambda reads what that entry put on 1310 for the shipment and splits it with largest-remainder allocation at three levels: across the shipment's SKUs the way that cost was spread (freight by volume, duty by goods value), then per SKU between units sold since the receipt and units on hand, then across the order lines that sold them. Each level adds up to the cent; the database checks `to_cogs + to_inventory = variance` per bill and per SKU. The sold share posts Dr 5010, Cr 1310 (`trueup:<event id>`); the on-hand share stays in 1310 and is added to the SKU's pool. Each affected order gets a new margin version with its share and the bill reference.
- **For BWF-INV-26-4471:** $285.00 over 935 units. 11 had been sold on orders #1001 to #1004 (3 oak tables, 4 lamps, 3 throws in 130, 1 in 150): $4.02 to 5010, $280.98 stays in stock. #1001 goes from $144.32 at sale to $142.06 final. #1005, sold on Dec 30 after the bill, is final at sale.
- **Versions.** `sales.order_margin` is append-only (trigger), keyed by order and version, with `kind` (estimated or final), `cause` (sale, true_up or refund), the reason and a check that the contribution equals its parts. `sales.order_margin_compare` shows the first and latest version side by side.
- **Shopify.** Orders and refunds come through Shopify's EventBridge partner event source (detail-type `shopifyWebhook`, the X-Shopify-* headers in `detail.metadata`, the REST resource in `detail.payload`). The stack creates the partner event bus and its rule only when the cdk context `shopify_event_source` names the source, since it exists only after the Shopify app points at the account. A rule filters `X-Shopify-Topic` to `orders/create` and `refunds/create` and sends them to `truemargin-sales` (SQS, DLQ after 20 tries), the same queue that takes Goods Received and the two bills from the default bus. One Lambda takes them one at a time under the posting lock. Orders are keyed by Shopify's order id, refunds by refund id, so a second delivery changes nothing. An order before its stock is layered, a refund before its order and a true-up before its bill is booked all wait on the queue. A refund is goods and shipping given back without tax (the refund's line subtotals and shipping refund), Dr 4020, Cr 1100; the payment fee stays on the margin, since Shopify keeps it. Test orders (`test: true`) are left out unless the context `shopify_accept_test_orders` is `true`, for a dev store.

## What is a stand-in

- **Cost layers.** The landed cost per SKU should come from the landed cost engine (`costing.landed_cost_unit`, day 10) and the WAC layers (`inventory.wac_layer`, day 14), which aren't built yet. Until then the Goods Received event carries `layers` (units, landed cost, volume, goods value per SKU), and `sales.cost_layer` and `sales.stock_movement` keep them. The layers must add up to what the receipt posted to 1310, or the event goes to a person. The running example's layers spread the $4,200.00 freight estimate by volume and the $5,722.18 duty and fees by goods value; real duty goes exactly per HTS line.
- **Payment fee and labels.** 2.9% + $0.30 per order (Shopify Payments' published US online rate) and a label price per unit by product (oak table $24.00, lamp $11.50, throws $7.25). The real fee comes from Shopify's payout transactions, the real label from the carrier's invoice.
- **Fixtures.** The Shopify events in `tests/fixtures/shopify/` were built from the documented webhook and EventBridge shapes on shopify.dev, not recorded from a store. Prices and tax are made up.

## Out of scope

- **Sales tax.** Shopify collects it and the merchant remits it; it is neither revenue nor cost and TrueMargin doesn't book it. The parser ignores the tax fields and a refund's tax.
- **Ad spend per order** and **returns to stock.** A refund gives money back; whether a returned item is resellable is the warehouse's call, so nothing goes back into stock here.
- **WAC across shipments.** A true-up gives the sold share to units of the SKU sold since that shipment's receipt, up to the shipment's units. With stock from two shipments in one pool, which units "were" this shipment's is a convention; day 14 will settle it with the WAC layers.

## Consequences

- The margin reported at sale is never lost. The ops dashboard (day 28) can show margin at sale and final for the same period, and how much moved when bills landed.
- The true-up for a small variance moves each order by cents or a few dollars. The mechanism is the same when a bill is far off (a demurrage charge, a duty reassessment), and then it is the difference between a profitable SKU and a loss.
- Stock per SKU (`sales.stock_movement`) sums to the Inventory account. The tests check that tie after the month's events.
- Nothing was deployed. `cdk synth` (through the infra tests) and the day 16 to 19 tests pass; pgvector-only tests from day 4 were not run locally.
