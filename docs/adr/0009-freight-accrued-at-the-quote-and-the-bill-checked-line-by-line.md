# 0009: Freight accrued at the quote when the box is loaded, and the forwarder's bill checked line by line

Status: accepted, day 9

## Context

SHP-1042 sails from Yantian on 2026-10-28. Bluewater Freight's bill for it arrives on 2026-12-28, after the goods are in the warehouse and some are sold. The margin reported in between (day 19) needs a freight figure, and the books (day 17) need a payable that the bill later replaces. PLAN.md names the producer of day 17's `Loaded On Board` and `Costs Accrued` as module 2; until today they were stand-in fixtures.

A forwarder's bill is many lines from different places (origin, ocean, destination, customs, free time), each priced on its own basis (per container, per bill of lading, per entry, per day). Some of those lines belong to the factory under the PO's Incoterm, and forwarders bill them anyway. Demurrage and detention come later, often on a separate bill, and under the FMC's 2024 rule (46 CFR 541) are only payable if invoiced within 30 days of the day they stopped running (an NVOCC passing them on has 30 more from the carrier's invoice).

## Options

1. **Accrue nothing; book the bill when it comes.** Simple, and the margin is wrong for two months.
2. **A flat percent of goods value for freight.** Easy, and wrong in both directions: a 40HC of oak tables and a 40HC of throws cost the same to move.
3. **Accrue from the forwarder's quote at loading, per charge; read the bill with BDA; compare per charge, and per container for free time.**

## Decision

- **Option 3.**
- **A quote is kept as sent.** `PUT /freight-quotes/{ref}`: forwarder, lane (`CNYTN-USNWK`), equipment, validity, and one line per charge with its basis and, for a per-day charge, the days assumed. Who stored it is the signed caller. A reference is never reused with other lines.
- **Seventeen charges, named once** (`truemargin/freight/charges.py`), each mapped to an Incoterms cost so the PO's term says who pays it, and to how day 10 spreads it (volume, value, entry line). A bill line is classified from its description, first match wins; one that matches nothing stops the bill for a person.
- **The estimate** is the valid quote for the forwarder and equipment on the ETD (else the newest, with a note), applied to the shipment's containers, bills and entries. A new estimate supersedes the old lines; nothing is edited.
- **Accrued when loaded.** One EventBridge rule takes day 6's `ContainerLoaded`. The Lambda makes the day 8 departure duty estimate if that Lambda hasn't yet, copies the freight estimate into accrued cost lines, writes the duty per SKU and the MPF and HMF, and announces `Loaded On Board` and `Costs Accrued` (source `truemargin`; its IAM grant allows those two detail-types). Each event is stored with the shipment (`logistics.cost_accrual`) the first time, and every later call answers with the stored one, so a retry or a second container sends identical events and day 17 posts them once. A shipment with no quote is not accrued; the invocation says so.
- **The bill** is a fourth blueprint in the day 2 pipeline (`truemargin-forwarder-invoice`). Its own arithmetic is checked first: quantity times rate per line, lines against the total, dollars only. A bill that doesn't add up is the forwarder's to reissue, and nothing is booked from it.
- **The comparison** is per charge against what is accrued: a charge the Incoterm puts on the seller (origin THC under FOB) is `seller_pays`; one nobody quoted is `not_quoted`; one billed at another amount is `amount_differs`, with the cause (quantity or rate); on the final bill a quoted charge missing is `not_billed`. Each raises an `ops.exception` (`freight_vs_accrual`, owner `ap_clerk`), keyed `freight:<bill>:<kind>:<charge>[:<box>]`, once.
- **The bill replaces the accrual.** A bill is final when it moves the goods and every empty is back; it replaces every accrued freight line except free time. Any bill replaces the lines of the charges it bills, for its containers. `Freight Billed` carries the freight amount (advanced duty is the 7501's) and the forwarder's vendor code.
- **Demurrage and detention are accrued per container when the empty is back** (a new `ContainerClosedOut` event at the end of the day 6 journey), from the terminal's dates, as cost lines. **They are not booked until invoiced.** A charge billed late need not be paid, a good share is disputed and waived, and accruing it to 2100 would make the freight bill's clearing wrong. When the invoice comes it is a `Freight Billed` of its own, not final: the 2100 balance is already cleared, so all of it goes onto the goods. It is checked against the terminal's dates per container, and against the FMC's 30 and 30 days.

## Consequences

- Landed cost (day 10) sees demurrage and detention the day the empty is back; the books see them only when invoiced. The two agree once the bill is in. An article in day 19's series reports margin before that; the free time it doesn't yet carry is listed on the shipment's costs.
- The quote's chassis days are an assumption. A chassis billed for four days against two quoted is a difference every time the truck waits; it is honest, and it is the AP clerk's to accept.
- The FMC's billing window is checked from the dates we have: the bill's date against the day the charge stopped. A forwarder bill dated more than 30 days after asks for the carrier's invoice date; past 60 it is disputed.
- The forwarder's vendor code is taken from the supplier master, else the books' vendor map by name. A forwarder in neither posts a payable with no vendor, which day 18's sync refuses until a person maps it.
- Bills in other currencies, quotes per CBM for LCL, and insurance priced as a percent are refused or noted, not computed.
- Rates and amounts in the example are illustrative.
- Nothing was deployed.
