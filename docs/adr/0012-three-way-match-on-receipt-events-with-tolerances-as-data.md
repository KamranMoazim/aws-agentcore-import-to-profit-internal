# 0012: Three-way match per PO line, run on a "Receipt stored" event, tolerances as data

Status: accepted, day 12

## Context

Three documents now describe each container, and each is written by someone else:

| Document | Says | Written by | Stored since |
| --- | --- | --- | --- |
| Purchase order | what we agreed to buy, at what price | us | day 1 |
| Commercial invoice | what the factory wants paid | the supplier | day 2 |
| Receipt | what the warehouse counted into stock | the 3PL, in Cin7 Core | day 11 |

Day 11 recorded the differences between the receipt and the packing lists, and left two of them to today on purpose: the lamps (5 short, 110.00 USD, 5%) and the throws (3 over, 256.50 CNY, 1.5%). They are money questions. Someone has to say what gets paid.

PLAN.md's decision rights say what the system may accept without a person:

| Variance | Accepted alone when | Otherwise |
| --- | --- | --- |
| Quantity on receipt | under 2% of the line and under $200, and the supplier has fewer than 3 such variances in 90 days | AP clerk |
| Unit price vs PO | under 1% and under $50 a line | AP clerk |

Facts that shape the design:

- Both factories are FOB Shenzhen (Yantian), T/T 30% deposit and 70% against a B/L copy. The invoice arrives weeks before the container, and the balance is paid before the goods are counted. So the match rarely holds back a payment. Its outcome is what we were owed back (day 13's debit note) and what goes into stock at what cost (day 14).
- The warehouse receives a container in passes. After pass 1, PO-1043's throws have 0 counted. That is not a 100% short.
- Under FOB the risk passed to us at loading. The 3 crushed oak tables were delivered by the factory.
- Dongguan Brightway invoices in CNY; the dollar limits need a USD amount. Real rates come on day 18.
- The two day 2 invoices agree with their POs on every unit price. Price variance exists in the running example only as a possibility.

Questions: what to match against what, when to run it, how to keep re-runs from duplicating rows and exceptions, and where the tolerance numbers live.

## Options

**When the match runs**

1. **Inside the poll Lambda, after the receipt is stored.** No new moving parts. But the poll's job is Cin7 (300 s timeout, a rate limit, a cursor). A failing match would fail the poll and hold the cursor, and every later consumer of a receipt (debit notes, landed cost, the inbox) would be added to the same function.
2. **The poll invokes a match Lambda asynchronously.** Decoupled in time, still a direct call: the poll knows about the match and about every future consumer.
3. **An SQS queue between them.** Durable and simple, one consumer per queue. A second consumer needs a second queue and a change to the poll.
4. **An event on EventBridge.** The poll says what happened ("Receipt stored", with the PO number and the receiving task ids). A rule routes it to the match. Day 13 or 21 add rules without touching the poll. Retries and a dead-letter queue are on the target.
5. **On a schedule** (every N minutes, match every open PO). Simple, but slow to react and it runs over POs where nothing changed.

**How a re-run behaves**

6. **Recompute and overwrite.** One row per line. History of what was decided, and on which inputs, is lost.
7. **Insert every run.** Full history, and an at-least-once event delivered twice leaves two identical results and two exceptions.
8. **Fingerprint the inputs.** Same inputs as last time: nothing written. A line whose inputs changed gets a new result version; the old one is kept and marked superseded.

**Where the limits live**

9. **In the code that judges each case** (`if pct < 2 and usd < 200`). Quick, and the numbers end up in three places.
10. **One frozen dataclass, recorded with every run.** One place, and every result says which limits judged it.

## Decision

- **Option 4, on the default event bus.** After each poll, the poll Lambda publishes one event per PO that got a stored receipt or was closed in Cin7: source `truemargin.receiving`, detail-type `Receipt stored`, detail `{"poNumber", "taskIds", "closed", "polledAt"}`. A PO touched only by a DRAFT count gets no event. Publishing happens before the cursor moves, so a failed publish (a `FailedEntryCount` raises) fails the poll and the next poll publishes again. The poll's role may `events:PutEvents` on the default bus only with `events:source` = `truemargin.receiving`. The rule `truemargin-receipt-stored` matches that source and detail-type and invokes `truemargin-match-on-receipt` with 2 retries and a maximum event age of 1 hour; what still fails goes to `truemargin-match-dlq` (SQS-managed encryption, TLS only, kept 14 days, only this rule may send to it). The default bus, not a custom one: one fewer resource, and the source condition keeps anyone else in the account from publishing as receiving.
- **Also on demand.** `GET /matches/{poNumber}` reads the current result. `POST /matches/{poNumber}` runs the same match now (IAM auth; the caller's IAM ARN is recorded as `triggered_by`). This covers the less common order: an invoice that arrives after the goods. A trigger on invoice arrival waits for day 21.
- **Option 8.** `matching.match_run` records every run that changed something: trigger, who, the tolerances and rates used. `matching.match_result` has one current row per PO line (`is_current`, `superseded_by`, and a unique index on the current row), with the inputs and their SHA-256. The run hash covers every line's hash; if it equals the latest run's, nothing is written and the response says `unchanged`. The PO header is locked (`FOR UPDATE`) for the run, so two deliveries of the same event cannot both insert.
- **What a line is matched on.** The PO line (in base units after day 4's unit of measure), every non-failed invoice line for that PO with the same item code, and the current receipt versions per SKU (`inventory.received_by_sku`). Cumulative over partial receipts and partial invoices. Per line, in order:
  1. Price: invoice amount against invoiced quantity x PO price. A difference is a `price` variance (1% and $50 a line).
  2. Billed more than ordered: `billed_over_order` (quantity rule).
  3. Three-way, against the count. Nothing counted and receiving open: `awaiting_receipt`. Fewer counted than billed and receiving open: `partial`, no variance, payable = counted. Fewer counted and receiving closed (Cin7 says RECEIVED): `quantity_short`, valued at the billed price, dated by the last receipt. More counted than billed: `quantity_over`, valued at the PO price. Counted but nothing billed: `awaiting_invoice`, with a note to accrue it at the PO price (received not invoiced).
  4. Damage: under E, F and C terms the damaged units still count as delivered (the claim is on our insurer or the carrier, raised by day 11). Under D terms they count as not delivered.
  5. Payable: received and billed, never more than either, at the invoice price if the price was accepted, else at the lower of PO and invoice price. The rest of the invoice is `disputed`.
  6. A variance inside tolerance leaves the line `matched`, with the variance stored, the rule that accepted it, and why. Outside, the line gets `short`, `over`, `billed_over_order` or `price_variance`, and an exception.
  Invoice lines whose item is not on the PO become a `not_on_po` result, never accepted alone.
- **Two-way when a person says so.** `matching.line_policy` holds a line's mode with a reason and the IAM ARN that set it. Two-way (PO x invoice) is for lines nobody counts into our warehouse: a mould or tooling charge, samples by courier, goods shipped straight to a marketplace warehouse. It is never inferred.
- **Option 10.** `truemargin/matching/tolerance.py` holds `TOLERANCES` (`decision-rights-v1`): quantity strictly under 200 bp, strictly under 20,000 USD cents, fewer than 3 prior quantity variances from the supplier in the 90 days before this one; price strictly under 100 bp and 5,000 USD cents. Percentages are judged on the exact fraction (`diff * 10000 < limit * basis`), never on the rounded percentage shown. Exactly 2% or exactly 200.00 USD goes to a person. A unit test reads PLAN.md and fails if the numbers drift apart. Day 23 puts the same numbers in Cedar.
- **USD for the dollar limits through a rate interface.** `RateProvider` with one implementation today, `STUB_RATES`: a fixed 7.1250 CNY per USD, described as a stub in every run's `rates` column. Day 18 replaces it. With no rate for a currency, the dollar limit cannot be checked, so the variance goes to a person.
- **The 90-day count** reads `matching.current_variance` for the supplier's other POs, plus the quantity variances found on earlier lines of the same run: those dated in (date - 90 days, date].
- **Exceptions.** Each outside variance upserts `ops.exception` with key `match:{po}:{line}:{kind}`, type `match.{kind}`, stage `matching`, owner `ap_clerk`, raised by `match-engine`, the invoice's document id, the amount in the line's currency, and the evidence (inputs, tolerances, rates, run). A re-run updates an open exception in place. A person's closed exception is never rewritten. If a re-match finds the variance gone (a recount found the 5 lamps), the open exception is set `resolved` with `clearedByMatch` in its evidence; only those can be reopened by a later match.
- **Variance keys are stable**: `{po}:{line}:{kind}`, for example `PO-1042:2:quantity_short`. `matching_repo.variance()` returns the current one by key for day 13.

## The running example

| Line | Ordered | Received (damaged) | Billed | Result |
| --- | --- | --- | --- | --- |
| PO-1042/1 OAK-SIDE-NAT | 240 | 240 (3) | 240 at 48.50 USD | `matched`, pay 11,640.00 USD. FOB: the 3 damaged were delivered; the claim is ours |
| PO-1042/2 LAMP-CER-SAGE | 100 | 95 | 100 at 22.00 USD | `short` 5, 110.00 USD, 5.00%: outside. Pay 2,090.00, dispute 110.00. Exception for the AP clerk |
| PO-1043/1 THROW-LIN-130 | 400 | 400 | 400 at 68.00 CNY | `matched`, pay 27,200.00 CNY |
| PO-1043/2 THROW-LIN-150 | 200 | 203 | 200 at 85.50 CNY | `matched` with `quantity_over` 3, 256.50 CNY = 36.00 USD, 1.50%: inside. Pay 17,100.00 CNY |

The 3 extra throws are kept at no supplier cost (`accepted_unbilled` = 3). Paying for units nobody billed invites a second invoice for the same goods. Sending 3 throws back to Dongguan costs more than they are worth. If the factory does bill them later, the new invoice line is matched like any other and the over disappears.

After pass 1 only, PO-1043's throws are `awaiting_receipt`, not short.

## Consequences

- Delivery is at least once and the poll republishes on every sighting; the run hash makes a repeat cost one read and no writes.
- A recount of one line changes the fingerprint of every line on the same receiving task (the receipt version is an input), so the oak line also gets version 2, with the same numbers. The history is longer; nothing is wrong in it.
- `quantity_short` uses the billed price (that is what we were charged for units that never came); `quantity_over` uses the PO price (that is what the units would have cost).
- Day 13 drafts the lamp debit note from `match:PO-1042:2:quantity_short` (110.00 USD, the Foshan invoice's document id). Day 14 values THROW-LIN-150 as 203 units at 17,100.00 CNY of supplier cost.
- The DLQ has no alarm yet. Day 28 adds alarms. Until then a failed match shows only as a message in `truemargin-match-dlq`, and `POST /matches/{poNumber}` reruns it.
- Two invoice lines for the same item on one PO line are summed. Two PO lines for the same item are not handled properly: the first takes all the billing and both see the same count. Our POs do not do that, and the module README says so.
- `ops.exception` statuses beyond `open` and `resolved` are day 5's and day 21's to define.
- New Lambdas: `truemargin-match-on-receipt` (60 s) and `truemargin-match-api` (30 s), arm64, Data API only. The poll gains `events:PutEvents` and `EVENT_BUS_NAME`. Cost: EventBridge custom events at 1.00 USD per million, a few a day.
- **Not run live.** The match ran only against the stored fixtures on a local Postgres 16. No event was put on a real bus, and no Lambda ran in AWS.
- **To run against the sandbox:** with day 11's Cin7 Core trial set up as in ADR 0011, deploy, receive PO-1042 in the trial, invoke `truemargin-cin7-poll`, and check `GET /matches/PO-1042` with `awscurl --service execute-api`. The rule's invocation count is in CloudWatch under `AWS/Events`, `TriggeredRules`. Then receive PO-1043 and repeat.
- Nothing was deployed. `cdk synth` and the test suite (625 tests) pass.
