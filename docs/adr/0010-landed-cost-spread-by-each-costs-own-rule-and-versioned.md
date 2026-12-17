# 0010: Landed cost spread by each cost's own rule, to the cent, and kept as versions

Status: accepted, day 10

## Context

SHP-1042 carries four SKUs in one 40HC: 240 oak side tables, 100 ceramic lamps and 600 linen throws in two sizes. By value the tables are 58% of the box. By volume they are 87%. Every cost on the shipment has to end up on a unit before day 19 can say what a sale earned, and the answer depends on which of those two numbers each cost follows.

The costs arrive over two months. Day 9 accrues freight at the quote and day 8 estimates the duty when the box is loaded. Demurrage and detention are accrued when the empty is back. The forwarder's two bills come in December, and the broker's 7501 sets the duty, MPF and HMF. Between those dates the margin needs a landed cost, and the person reading it needs to know whether it is an estimate.

## Options

1. **One rate for everything: total cost over total goods value, applied to each line.** The usual spreadsheet. It undercosts bulky, cheap goods and overcosts dense, dear ones every time.
2. **One method per shipment, chosen by a person.** Better, and still wrong: the ocean freight follows the space a line takes, the duty follows its HTS number and value, and the broker's fee follows the entry lines.
3. **A method per cost, from the charge it is; every run kept as a version; per unit to four places.**

## Decision

- **Option 3.**
- **Six methods** (`truemargin/costing/allocate.py`): `volume`, `weight`, `value`, `quantity`, `exact` and `entry_line`. They are the same six names day 9's charge table uses, so a freight charge's method is the one written next to it there, and a test keeps the two lists the same.
- **Which cost goes how.**
  - Freight goes by the method on its charge: ocean freight, BAF, terminal handling, drayage, chassis, demurrage and detention by volume; the broker's entry fee and the ISF by entry line.
  - Duty is exact. Before the 7501 it goes to the SKU day 8 estimated it for. After, it goes to the lines with the 7501 line's HTS number, split by value when one entry line covers two SKUs (the two throws).
  - MPF and HMF go by value, because both are charged on value.
  - `entry_line` gives each HTS number an equal share, then splits that share by value inside it.
- **Fallbacks are said out loud.** A line with no volume (no packing list yet) makes a volume cost go by weight, then by value, and the run's notes say which cost moved and why. A 7501 HTS number that matches no line goes by value with a note. The run isn't refused, because a margin with a note is more use than no margin.
- **Every cent lands somewhere.** Each split uses the largest-remainder method on whole cents, ties to the earlier line, with lines sorted by key. Hypothesis checks that the parts always sum to the cost, that no part is a cent or more from its exact share, that line order changes nothing, and that credits split the same way.
- **Goods are in dollars at one ECB rate per PO.** That is the rate on the commercial invoice date, else the loaded-on-board date, no more than seven days old, rounded half-even, then split across the PO's lines by foreign value. With no rate the shipment waits (409 from the API, `waiting` from the Lambda) until the rate is published. The supplier's deposit was booked at its own rate; that difference is FX gain or loss in the books (day 18), not cost.
- **Versions, never edits.** `costing.landed_cost_run` holds the totals, the FX used, the notes and a SHA-256 of the inputs. `landed_cost_allocation` holds every cost's share of every line. `landed_cost_unit` holds per-SKU totals and the cost per unit to four decimals. A run whose inputs hash the same as the latest makes no new version, so a retried event changes nothing. The database refuses an update and a duplicate version, and a check keeps each run's total equal to its parts.
- **Estimate or final.** A run is `final` only when every cost line is a bill (actual) and the duty is the 7501's. Anything accrued makes it an `estimate`.
- **Free time is in the cost, not on the books.** Demurrage and detention accrued at close-out are part of what the goods cost, so they are allocated. They are also marked `not_on_books`, because day 9 doesn't book them until invoiced. The difference is shown per SKU until the bill arrives and takes it to zero.
- **When it runs.** One EventBridge rule takes `Costs Accrued`, `Freight Billed` and `Entry Summary Filed` (source `truemargin`, two retries). The freight accrual Lambda recomputes after free time itself, because no event goes out for it. The API reads any version, recomputes on request, and gives a SKU's cost per unit across versions. Neither function may put events: a landed cost is a view of costs already recorded.

## Consequences

- SHP-1042's oak table costs $75.63 a unit at departure by volume, against $70.84 if the freight went by value: $4.79 a table, on 240 tables. The throws carry the other side of it.
- Per unit means per unit invoiced and ordered, not received. A shortage found at receiving (day 13) is the factory's to credit, and the debit note doesn't change the cost of the units that came.
- Packing list volumes are used even when the packing list itself needs review for a mistyped total. The lines are what the factory packed; the total is the factory's typo.
- Day 19 reads cost per unit from its own stand-in table today. `costing.landed_cost_unit` is the interface PLAN.md names for it; switching over is day 19's change, not this one's.
- One ECB rate per PO is simpler than CBP's certified rate for the entry date. The two differ by a fraction of a percent; the duty is the 7501's either way.
- Rates and amounts in the example are illustrative.
- Nothing was deployed.
