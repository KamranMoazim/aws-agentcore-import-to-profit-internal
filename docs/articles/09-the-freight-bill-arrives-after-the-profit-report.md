# The Freight Bill Arrives After the Profit Report: Accruing Freight at the Quote and Checking the Forwarder's Bill on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 9, store a real or redacted forwarder quote, run SHP-1042's journey from day 6, drop a real or redacted forwarder invoice into the inbox, check the "What you should see" table, and take the screenshots marked Image. The rates and amounts in this article are illustrative; check them before relying on any of them.]

SHP-1042 sailed from Yantian on Oct 28. The oak side tables were in the warehouse in Newark on Dec 10, and the first ones sold the same week.

Bluewater Freight's bill for moving them is dated Dec 28. The demurrage bill is dated Jan 8.

So for weeks, every sale from that container was reported with a freight cost that nobody had been billed yet. Most small importers handle that in one of two ways: they leave freight out until the bill comes, so the margin looks great and then drops, or they use a flat percentage of the goods' value, which is wrong in both directions. A 40-foot box of oak tables and a 40-foot box of linen throws cost the same to move.

This is day 9 of TrueMargin, a 30-day build of an importer's back office on AWS. Today: the forwarder's quote stored line by line, freight accrued from it the day the container is loaded, the forwarder's bill read by Bedrock Data Automation and compared with the quote charge by charge, and demurrage and detention held to the FMC's billing rule.

## What a forwarder's bill is made of

A forwarder bills one shipment in many lines, and each line comes from a different place:

- **Origin**: trucking to the port, export clearance, origin terminal handling (OTHC).
- **The ocean leg**: ocean freight, the bunker (fuel) surcharge, peak season surcharges.
- **Destination**: destination terminal handling (DTHC), the documents and delivery order, drayage (the truck from the terminal to the warehouse) and the chassis the container rides on.
- **Customs**: the broker's entry fee and the ISF filing. Duty itself is the 7501's (day 8); a forwarder that advances it puts it on the bill, and that line isn't freight.
- **Free time**: demurrage and detention, when the box stayed too long (day 6).

Each line is priced its own way: per container, per bill of lading, per entry, per day.

And some of those lines aren't yours to pay. SHP-1042 was bought FOB Yantian. Under FOB, everything up to the goods being on board is the factory's: the origin trucking, export clearance and origin THC. Forwarders bill them to the importer anyway, because the importer is the one who called them. TrueMargin maps each of 17 charges to the Incoterms cost it is (day 1), so the PO's term says who pays it.

## The running example

Bluewater's quote for a 40HC from Yantian to Newark, valid Sep 15 to Nov 30:

| Charge | Basis | Amount |
| --- | --- | --- |
| Ocean freight | per container | $2,650 |
| Bunker surcharge | per container | $370 |
| Destination THC | per container | $395 |
| Documentation | per bill of lading | $65 |
| Customs entry | per entry | $145 |
| ISF filing | per bill of lading | $35 |
| Drayage | per container | $450 |
| Chassis | $45 a day, 2 days | $90 |
| **Total** | | **$4,200** |

The container is loaded on Nov 3, so $4,200 is accrued that day, along with day 8's duty estimate.

The bill, BWF-INV-26-4471, comes to **$4,485**. It's $285 over, and the two reasons are different kinds of problem:

- **Origin THC, $195.** Under FOB, that's the factory's. It's a dispute with the forwarder, or a claim against the factory.
- **Chassis, 4 days instead of 2, $90 more.** The truck waited. That's real, and it's the AP clerk's to accept.

Then the free time. Day 6's tracking said the box left the terminal on Dec 10, two days after the last free day, and the empty came back on Dec 16, two days late. That's $300 of demurrage and $250 of detention, accrued when the empty came back.

The demurrage bill, BWF-INV-27-0009, comes to **$675**: demurrage for 2 days at $150, detention for **3** days at $125. The terminal's own dates give 2 days of detention, so one day, $125, is a difference for the AP clerk.

## What I built

[Image: docs/diagrams/day09-the-freight-bill-arrives-after-the-profit-report.png]

1. **The charges** (`truemargin/freight/charges.py`), pure Python: 17 charges, each with its Incoterms cost, its usual basis and how day 10 will spread it over the units.
2. **Quotes and the estimate** (`truemargin/freight/quote.py`): the valid quote for the forwarder and equipment on the sailing date, applied to the shipment's containers, bills and entries.
3. **The bill** (`truemargin/freight/bill.py`): read from BDA's output, its own arithmetic checked, then compared with what's accrued.
4. **A fourth blueprint** (`truemargin/blueprints/forwarder_invoice.json`) in day 2's document pipeline.
5. **A migration** (`V020__freight.sql`): `logistics.freight_quote`, `logistics.freight_bill`, `logistics.cost_line` and `logistics.cost_accrual`.
6. **Two Lambdas and three routes**: the accrual (from EventBridge), and `PUT /freight-quotes/{ref}`, `POST /shipments/{ref}/freight-estimate`, `GET /shipments/{ref}/costs` behind IAM.
7. **The producer for day 17's stand-ins.** `Loaded On Board` and `Costs Accrued` used to be fixtures in day 17's tests. Now this module sends them, and `Freight Billed` comes from the bill.

## How it works (follow the numbers)

1. Day 6's journey puts `ContainerLoaded` on the default bus when the box is on board, and now also `ContainerClosedOut` when the empty is returned.
2. A rule sends both to the freight-accrual Lambda.
3. On loading, it makes day 8's duty estimate if that hasn't run yet, copies the freight estimate into accrued cost lines, and stores the two events it's about to send.
4. It puts `Loaded On Board` and `Costs Accrued` on the bus. Day 17 books them. On close-out, it accrues demurrage and detention per container instead, and announces nothing.
5. The forwarder emails the invoice. Day 2's pipeline reads it with the new blueprint.
6. The normalizer checks the bill's arithmetic, compares it with the accrual and raises each difference for the AP clerk.
7. When the bill adds up, it replaces the accrued lines and puts `Freight Billed` on the bus.
8. The forwarder's quote is stored through the API when it's agreed.
9. The AP clerk works each difference, and reads the shipment's costs so far.

## The key code

### The bill only settles what it charges

```python
moves_goods = any(ln.code not in FREE_TIME for ln in freight_lines)
charged = {(ln.code, ln.container) for ln in freight_lines if ln.code in FREE_TIME}
accrued = [a for a in accrued if (a.code in FREE_TIME and (a.code, a.container) in charged)
           or (a.code not in FREE_TIME and moves_goods)]
```

My first comparison took everything accrued for the shipment and compared it with the bill. By the time the freight bill came, the free time was accrued too, so the bill looked $550 short of a $4,750 accrual.

A freight bill settles the freight. A demurrage bill settles the demurrage for the containers it names. Each bill is compared only with the accrued lines it settles, and the rest stay accrued for their own bill.

### Each difference is named by what it means

```python
if sellers(code, terms):
    out.differences.append(Difference("seller_pays", code, ...))
    continue
...
if not acc:
    out.differences.append(Difference("not_quoted", code, ...))
...
if amount != acc_amount:
    out.differences.append(Difference("amount_differs", code,
        f"{name}: billed {_usd(amount)}, accrued {_usd(acc_amount)} ({_why(lines, acc)})", ...))
```

"The bill is $285 over" tells the AP clerk nothing. "Origin THC ($195.00) is the factory's under FOB" and "Chassis: billed $180.00, accrued $90.00 (4 billed against 2 quoted)" tell them who to call. On the final bill, a quoted charge that never turned up is `not_billed`, because a forwarder that forgot to bill something will remember later.

Each difference becomes an exception in `ops.exception`, keyed `freight:<bill>:<kind>:<charge>[:<container>]`, so a bill that's read twice raises each one once.

### The events are stored before they're sent

```sql
CREATE TABLE logistics.cost_accrual (
    event_id     text NOT NULL UNIQUE,
    shipment_id  bigint NOT NULL REFERENCES logistics.shipment(id),
    detail_type  text NOT NULL CHECK (detail_type IN ('Loaded On Board', 'Costs Accrued')),
    detail       jsonb NOT NULL,
    ...
```

EventBridge delivers at least once, and a shipment with two containers is loaded twice. Day 17 posts each event id once, and refuses a second event with the same id and a different body. So the accrual stores the two events the first time, and every later call sends the stored ones back, byte for byte. A redelivery can't book freight twice, and a quote changed in between can't make it disagree with itself.

## Demurrage, detention and the FMC

Demurrage is charged for the container sitting at the terminal past its free days. Detention is charged for keeping the carrier's box (outside the terminal) past its free days. Both are per container, per day, and both come long after everything else.

Since May 28, 2024, the FMC's rule (46 CFR 541) says a carrier or terminal has to invoice demurrage and detention within 30 days of the day the charges were last incurred. A forwarder passing them on as an NVOCC gets 30 more days from the carrier's invoice. A charge billed late doesn't have to be paid.

So every free-time line on a bill is checked two ways:

- **against the terminal's dates** from day 6, per container: days billed against days the record gives;
- **against the dates in the rule**: a bill dated more than 30 days after the charge stopped asks for the carrier's invoice date, and one past 60 days is marked for dispute.

SHP-1042's detention stopped on Dec 16, and the bill is dated Jan 8. That's in time.

## The gotcha: demurrage is accrued, but not booked

I first accrued demurrage and detention to account 2100 (accrued freight) like everything else. Then day 17's clearing broke.

When the final freight bill arrives, day 17 clears the whole 2100 balance for the shipment against the payable. If the free time is in 2100, the freight bill clears it, and then the demurrage bill has nothing left to clear.

There's also a better reason to leave it out of the books. A good share of demurrage and detention is disputed and waived, and some of it is billed late and never owed. Booking it as a liability the day the empty comes back states something the company doesn't know yet.

So free time is accrued as cost lines (landed cost on day 10 sees it the day the empty is back) and booked only when it's invoiced, as a `Freight Billed` that isn't final. The books and the landed cost agree once the bill is in. Until then, the shipment's costs list the free time the books don't carry yet.

## Testing it without AWS

```bash
pip install -r requirements-dev.txt
pytest
```

- **Unit tests**: each of the 17 charges classified from real-looking descriptions, who pays each under FOB, CIF and EXW, the estimate from a quote for one and two containers, a quote that expired or is for other equipment, the bill's arithmetic checks, every kind of difference, the bill only settling what it charges, free time against the terminal's dates, and the FMC dates.
- **Database tests** on a local Postgres: a quote kept with who stored it and never changed, a new estimate superseding the old, loading accruing freight and duty once and announcing it once, free time accrued per container once, a shipment with no quote waiting, the freight bill replacing the accrual with two differences for the AP clerk, the demurrage bill settling the free time and raising one day of detention, a bill read twice, a duplicate bill number held, and a bill that doesn't add up not announced.
- **A contract test with day 17's posting rules**: my events go through day 17's journal in place of its stand-ins. The bill's $285 over the quote lands on the goods, and the demurrage bill's $675 too.
- **Infrastructure tests**: the rule on `ContainerLoaded` and `ContainerClosedOut`, who may put which event, the three routes, the fourth blueprint, and day 6's journey announcing the close-out.

The quote and both bills are made up (`scripts/make_freight_fixtures.py`), and so is BDA's output for them.

1,622 tests pass, and the 3 live API tests are skipped. `cdk synth` passes.

## Deploy and see it working

```bash
npx cdk deploy --all
awscurl --service execute-api -X PUT "$API_URL/freight-quotes/BWF-Q-26-0915" \
  -d @tests/fixtures/example/freight_quote_bwf.json
awscurl --service execute-api -X POST "$API_URL/shipments/SHP-1042/freight-estimate"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/costs"
```

What you should see:

| You try | What should happen |
| --- | --- |
| `PUT /freight-quotes/{ref}` without SigV4 | 403 |
| The same quote reference with other lines | 400 |
| `ContainerLoaded` for SHP-1042 | $4,200 of freight accrued, the duty estimate, `Loaded On Board` and `Costs Accrued` on the bus |
| `ContainerLoaded` again | The same two events, byte for byte |
| `ContainerLoaded` with no quote | Nothing accrued; the invocation says it's waiting |
| `ContainerClosedOut` | $300 demurrage and $250 detention accrued; no event |
| The $4,485 bill in the inbox | Two differences for the AP clerk, the accrual replaced, `Freight Billed` with vendor `BWF` |
| The $675 demurrage bill | One difference: 3 days of detention billed, 2 recorded |
| A bill whose lines don't add up | Stored as `needs_review`; no `Freight Billed` |

[Image: costs-view.png - the GET /shipments/SHP-1042/costs response after both bills]

Cost: the accrual is a few database writes per container. Each bill is a page or two of BDA.

## Close

Freight is the cost that turns up after the goods are sold. Leave it out and the margin is wrong for two months. Guess it as a percentage and it's wrong forever.

SHP-1042 was accrued at $4,200 the day it was loaded, from the forwarder's own quote. The bill came in at $4,485, and the $285 is two named differences: one that's the factory's, and one where the truck waited. The demurrage bill came in at $675, a day of detention more than the terminal recorded.

Tomorrow: landed cost. Goods, freight, duty and free time spread over every unit, by volume, value or entry line, and versioned so you can see what the margin looked like before the bills came in.

How do you account for freight before the forwarder's bill arrives: from the quote, a percentage, or not at all?
