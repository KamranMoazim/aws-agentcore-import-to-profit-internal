# Landed Cost Is a Set of Allocation Rules, Not One Number: Spreading Freight, Duty and Fees per Unit on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 10 on top of days 6 to 9, run SHP-1042's journey, its packing lists, both forwarder bills and the 7501 through the inbox, check the "What you should see" table, and take the screenshots marked Image. The rates and amounts in this article are illustrative; check them before relying on any of them.]

One 40-foot container from China held 240 oak side tables, 100 ceramic lamps and 600 linen throws in two sizes.

The tables are 58% of what the goods cost. They also take 87% of the space in the box.

So how much of the $4,200 freight bill does one oak table carry? Spread by value, it's $9.99. Spread by volume, it's $14.77. On 240 tables, that's about $1,150 of freight landing on the wrong products, and the throws look worse than they are while the tables look better.

That's the whole problem with "landed cost" as one percentage on top of the invoice. It's not one number. It's a rule for each cost, and the rules disagree.

This is day 10 of TrueMargin, a 30-day build of an importer's back office on AWS. Today: every cost on a shipment spread over its lines by its own method, to the cent, and kept as versions, so you can see the estimate at departure and the final number when the last bill is in.

## What goes into landed cost

Landed cost is what a unit cost you by the time it's on your shelf:

- **Goods**: the supplier's invoice, in dollars.
- **Freight**: ocean freight, surcharges, terminal handling, drayage, chassis (day 9).
- **Duty**: the tariff on each HTS number, from the broker's 7501 (day 8).
- **Fees**: the Merchandise Processing Fee (MPF) and the Harbor Maintenance Fee (HMF), both a percentage of value.
- **Broker and filing fees**: the customs entry and the ISF.
- **Free time**: demurrage and detention when the box stayed too long (day 6).

Each one has a natural way to be shared:

| Cost | Spread by | Why |
| --- | --- | --- |
| Ocean freight, bunker, THC, drayage, chassis | Volume | A container is sold by space. A sofa costs more to ship than a box of scarves worth the same |
| Demurrage, detention | Volume | They're charged per container, and the container is space |
| Duty | Exact, per HTS line | The 7501 says which HTS number paid what, at its own rate |
| MPF, HMF | Value | Both are charged as a percentage of value |
| Customs entry, ISF | Entry line | The broker's work grows with the number of HTS lines, not the value |
| Cargo insurance | Value | It insures value |
| Air freight | Weight | Air is sold by chargeable weight |
| Labels, inspection per unit | Quantity | Each unit costs the same |

Accounting teams argue about some of these, and that's fine. The point is that the rule is written down per cost, and the system follows it every time.

## The running example

SHP-1042 is two POs in one 40HC:

| SKU | Units | Goods (USD) | Volume | HTS |
| --- | --- | --- | --- | --- |
| Oak side table | 240 | $11,640.00 | 49.44 m³ | 9403.60.8081 |
| Ceramic lamp | 100 | $2,200.00 | 3.86 m³ | 9405.21.6000 |
| Linen throw 130 | 400 | $3,798.88 | 2.16 m³ | 6301.90.0030 |
| Linen throw 150 | 200 | $2,388.27 | 1.56 m³ | 6301.90.0030 |

The throws were invoiced at 44,300 yuan. At the ECB rate of 7.16 that's $6,187.15, split across the two sizes by their yuan value.

What each unit cost as the bills came in:

| SKU | Goods per unit | At departure | Empty back (free time) | Final |
| --- | --- | --- | --- | --- |
| Oak side table | $48.50 | $75.63 | $77.61 | **$79.10** |
| Ceramic lamp | $22.00 | $31.78 | $32.15 | **$32.43** |
| Linen throw 130 | $9.50 | $11.44 | $11.49 | **$11.53** |
| Linen throw 150 | $11.94 | $14.45 | $14.53 | **$14.59** |

- **At departure** (Nov 3): the forwarder's $4,200 quote, day 8's duty estimate, MPF and HMF. $28,795.41 in all.
- **Empty back** (Dec 16): $550 of demurrage and detention accrued. $29,345.41.
- **Final** (Jan 8): the broker's duty, MPF and HMF from the 7501, and $5,160 of freight billed. $29,756.49.

The oak table went from $48.50 on the invoice to $79.10 landed. Most of that is the 25% duty and the space it takes in the box.

And if the freight had gone by value instead of volume, at departure:

| SKU | By volume | By value | Difference |
| --- | --- | --- | --- |
| Oak side table | $75.63 | $70.84 | $4.79 too cheap |
| Ceramic lamp | $31.78 | $33.48 | $1.70 too dear |
| Linen throw 130 | $11.44 | $12.97 | $1.53 too dear |
| Linen throw 150 | $14.45 | $16.30 | $1.85 too dear |

A throw priced at $19.99 on that basis looks like it makes $3 less than it does. The tables carry the difference.

## What I built

[Image: docs/diagrams/day10-landed-cost-is-a-set-of-allocation-rules.png]

1. **The allocation rules** (`truemargin/costing/allocate.py`), pure Python: six methods, `volume`, `weight`, `value`, `quantity`, `exact` and `entry_line`. They're the same names as day 9's charge table, so each freight charge already knows how it's spread.
2. **The engine** (`truemargin/costing/engine.py`): goods per line, every cost allocated, per-SKU totals and the cost per unit to four decimals, estimate or final.
3. **The inputs** (`db/costing_repo.py`): PO lines with their SKU and HTS number, volume and gross weight from the packing lists, goods in dollars at the ECB rate, the cost lines from day 9 and the 7501's lines from day 8.
4. **A migration** (`V021__landed_cost.sql`): `costing.landed_cost_run`, `costing.landed_cost_allocation` and `costing.landed_cost_unit`. Insert-only, one version at a time.
5. **Two Lambdas and three routes**: the recost on EventBridge, and `GET` and `POST /shipments/{ref}/landed-cost` and `GET /skus/{sku}/landed-cost` behind IAM.

## How it works (follow the numbers)

1. A cost changes: day 9 announces `Costs Accrued` at loading and `Freight Billed` for each bill, and day 8 announces `Entry Summary Filed` for the 7501.
2. A rule sends all three to the landed-cost Lambda.
3. It reads the shipment's lines and costs, spreads each cost, and stores a new version with every cost's share of every line, but only if the inputs changed.
4. Free time sends no event (it isn't booked yet), so day 9's accrual Lambda recosts the shipment itself when the empty is back.
5. A person reads any version through the API, or asks for a recompute.
6. Day 19 reads the latest cost per unit for margins.

## The key code

### Every cent lands somewhere

$145 split three ways is $48.33, $48.33 and $48.33, which is $144.99. A landed cost that loses a cent per cost per shipment won't tie to the general ledger, and someone will spend an afternoon finding out why.

Every split goes through one function on `Money`, the largest-remainder method on whole cents:

```python
def split(self, weights: list[int]) -> list["Money"]:
    total_w = sum(weights)
    sign = -1 if self.minor < 0 else 1
    whole = abs(self.minor)
    floors = [whole * w // total_w for w in weights]
    remainders = [whole * w % total_w for w in weights]
    left = whole - sum(floors)
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
    for i in order[:left]:
        floors[i] += 1
    return [Money(sign * f, self.currency) for f in floors]
```

Integers only, no floats. The cent that's left over goes to the line closest to deserving it, and a tie goes to the earlier line. A credit splits the same way, with the sign put back at the end. Lines are sorted by key first, so the same shipment always gets the same cents.

### One function, six rules

```python
def allocate(cost: Cost, lines: Iterable[Line]) -> Split:
    lines = sorted(lines, key=lambda ln: ln.key)
    if cost.method == "exact":
        targets = _targets(cost, lines)                           # by SKU, or by HTS number
        return Split("exact", _by(cost.amount, targets, "value"))
    if cost.method == "entry_line":
        groups = group_by_hts(lines)                              # one share per HTS number
        ...
    parts = _by(cost.amount, lines, cost.method)
    if parts is not None:
        return Split(cost.method, parts)
    for alt in FALLBACK.get(cost.method, ()) + ("quantity",):    # volume -> weight -> value
        parts = _by(cost.amount, lines, alt)
        if parts is not None:
            return Split(alt, parts, fallback_from=cost.method)
```

`_by` returns `None` when a line has nothing to weigh by, like a line with no volume. That's how the fallback knows to move on.

### A version only when something changed

```python
h = inputs_hash(inp.lines, inp.costs, inp.duty_final)
with db.transaction() as tx:
    tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": f"landed:{shipment_id}"})
    latest = _latest(tx, shipment_id)
    if latest is not None and latest["inputs_hash"] == h:
        return {..., "changed": False}
    version = (latest["version"] if latest else 0) + 1
```

EventBridge delivers at least once, and the Lambda retries twice. Hashing the inputs means a retry, or two bills arriving together, never makes a version that says nothing new. The advisory lock means two runs for one shipment can't both take version 4.

## When the packing list isn't in yet

Volume comes from the packing list. If the factory hasn't sent it, there's no volume, and a volume rule has nothing to work with.

The tempting fix is to quietly use value. Then the number looks right and isn't.

So the engine falls back, from volume to weight to value, and says so on the run:

```
bunker, chassis, demurrage, dest_thc, detention, documentation, drayage, ocean_freight:
spread by value, not volume, because a line has no volume (no packing list?)
```

With no packing list, the oak table showed $72.17. When the packing lists arrived and the shipment was recosted, it moved to $77.61. Same total, different shares, and the note was gone.

## The gotcha: the 7501 doesn't know your SKUs

Day 8 estimated duty per SKU, so before the 7501 arrived, "exact" meant "this SKU's duty goes to this SKU's lines".

Then the broker filed the entry. The two throw sizes share HTS 6301.90.0030, so the 7501 has one line for both: $929.10 of duty, with no idea which part belongs to which size.

My first version matched the 7501's duty by SKU and found nothing. So now an exact cost can target an HTS number instead of a SKU: the 7501's line goes to every line with that number, split by value within them. The 130 cm throws take $570.46 and the 150 cm throws take $358.64.

If a 7501 line has an HTS number that matches no line (the broker classified something differently from you), it goes by value with a note. That's also a sign that day 8's classification and the broker's disagree, and someone should look.

## Final means every cost is a bill

A run is **final** only when every cost line is from a bill and the duty is from the 7501. Anything still accrued makes it an **estimate**.

SHP-1042's versions, in the order the costs arrived:

| Version | Why | Basis | Total |
| --- | --- | --- | --- |
| 1 | Free time accrued (no packing list yet) | estimate | $29,345.41 |
| 2 | Packing lists in | estimate | $29,345.41 |
| 3 | 7501 filed, Dec 4 | estimate | $29,346.49 |
| 4 | Freight bill, $4,485, Dec 28 | estimate | $29,631.49 |
| 5 | Demurrage bill, $675, Jan 8 | **final** | $29,756.49 |

The freight bill came in $285 over the quote, and the demurrage bill $125 over the free time accrued for it (the day of detention the terminal didn't record, from day 9). The 7501's duty, MPF and HMF were $1.08 more than day 8's estimate. Version 5 is final because it's the first with no accrued cost left. Each change is a new version, and the old ones stay readable.

One more thing: demurrage and detention are in the landed cost from the day the empty is back, but day 9 doesn't book them until they're invoiced. Each run says how much of its cost isn't on the books yet (`notOnBooks`, $550 on version 1), so the margin and the general ledger can be reconciled.

## Testing it without AWS

```bash
pip install -r requirements-dev.txt
pytest
```

- **Property tests with Hypothesis**: for any lines and any amount, including credits and lines with no volume or weight, the parts sum to the cost exactly, no part is a cent or more away from its exact share, shuffling the lines changes nothing, and a whole landed cost adds up to the goods plus the costs.
- **Unit tests**: each method on SHP-1042, exact by SKU and by HTS number, the broker's fee by entry line, the fallbacks and their notes, the departure cost per unit for all four SKUs, value against volume, free time not on the books, estimate against final, and the inputs hash.
- **Database tests** on a local Postgres: the first estimate from `Costs Accrued` (and no new version on a retry), free time recosting at close-out, the packing lists moving the freight to the tables, both bills and the 7501 fed through the Lambda as EventBridge delivers them, the final cost per unit, older versions and a SKU's history over the API, the database refusing an edited run, and a yuan PO with no rate waiting.
- **Infrastructure tests**: the rule on the three cost events, neither function allowed to put events, the three signed routes.

1,653 tests pass, and the 3 live API tests are skipped. `cdk synth` passes.

## Deploy and see it working

```bash
npx cdk deploy --all
awscurl --service execute-api -X POST "$API_URL/shipments/SHP-1042/landed-cost"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/landed-cost"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/landed-cost?version=1"
awscurl --service execute-api "$API_URL/skus/OAK-SIDE-NAT/landed-cost"
```

What you should see:

| You try | What should happen |
| --- | --- |
| Any route without SigV4 | 403 |
| `Costs Accrued` for SHP-1042 | Version 1, estimate |
| The same event again | No new version |
| `POST .../landed-cost` with nothing new | 200, `changed: false` |
| The packing lists arrive, then `POST` | 201, a new version, the volume notes gone |
| The 7501, then both bills | Final on the last bill, $79.10 an oak table |
| `?version=two` | 400 |
| A yuan PO with no ECB rate yet | 409, and the Lambda says it's waiting |

[Image: landed-cost-view.png - the GET /shipments/SHP-1042/landed-cost response, final version]

[Image: sku-history.png - GET /skus/OAK-SIDE-NAT/landed-cost, every version]

Cost: a run is a handful of queries and three inserts. It runs a few times per shipment.

## Close

Landed cost isn't a markup. It's a set of rules: freight by the space a product takes, duty by its HTS line, fees by value, the broker by entry line. Change one rule and the margin moves between products.

SHP-1042's oak table cost $48.50 on the invoice and $79.10 landed. Spread the freight by value and you'd think it cost $4.79 less, and you'd think the throws cost more. Both mistakes end up in a price.

That's module 2 done: the container tracked, its delays priced, its duty and freight accrued and checked, and every cost on a unit. Next is module 3: what the warehouse received, which is a fact, against what the supplier invoiced, which is a claim.

How do you spread freight across products in one container: by value, by volume, or one percentage on everything?
