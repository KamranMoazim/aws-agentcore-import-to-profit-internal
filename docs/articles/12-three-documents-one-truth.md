# Three Documents, One Truth - a Three-Way Match on Aurora, EventBridge and Tolerances as Data

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. The match ran only on a local Postgres 16 with the fixtures from days 2, 3 and 11. Deploy day 12 on top of day 11, receive PO-1042 and PO-1043 in the Cin7 Core trial, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Foshan Lianyi's invoice LY-CI-260918 is dated 18 October. It bills 100 sage ceramic lamps at 22.00 USD. The terms are 30% deposit and 70% against a copy of the bill of lading, so the balance goes out before the container lands.

On 24 November the warehouse in Newark counts 95 lamps.

Five lamps, 110.00 USD. Is that a rounding error to wave through, or money to get back? And who decides?

This is day 12 of TrueMargin, a 30-day build of an importer's back office on AWS. Yesterday the warehouse told us what arrived. Today three documents meet, line by line, and the system says what it may accept on its own and what goes to a person.

## Three documents, three authors

| Document | Says | Written by |
| --- | --- | --- |
| Purchase order | What we agreed to buy, at what price | Us |
| Commercial invoice | What the factory wants paid | The supplier |
| Receipt | What was counted into stock | The warehouse |

None of them is the truth alone. The PO is a promise. The invoice is a claim. The receipt is a count, made by people with a forklift and a deadline. A three-way match holds all three against each other for every PO line, and pays only for what was ordered, received and billed, at the price we agreed.

What can come out of it:

| Status | When | What happens |
| --- | --- | --- |
| `matched` | All three agree, or the difference is inside tolerance | Pay as billed. Any small variance is still recorded, with the rule that accepted it |
| `awaiting_receipt` | Billed, nothing counted yet | Nothing. Under FOB the invoice comes weeks before the container |
| `partial` | Some counted, receiving still open | Payable up to the count. Not a short yet |
| `short` | Receiving closed, fewer counted than billed, outside tolerance | Exception for the AP clerk |
| `over` | More counted than billed, outside tolerance | Exception for the AP clerk |
| `price_variance` | Invoice price differs from the PO, outside tolerance | Exception for the AP clerk |
| `awaiting_invoice` | Counted, not billed yet | Accrue it at the PO price: received not invoiced |

There is also a two-way match: PO against invoice, no receipt. It is for lines nobody counts into our warehouse. A mould charge for a new lamp base. Samples sent by courier. Goods the factory ships straight to a marketplace warehouse. Matching those three-way would leave them `awaiting_receipt` forever. A person sets a line to two-way, with a reason, and their IAM identity is stored with it. The system never guesses.

## The limits, written down once

PLAN.md has a table called decision rights. Two rows are about today:

| Variance | The system accepts it alone when | Otherwise |
| --- | --- | --- |
| Quantity on receipt | Under 2% of the line and under $200, and the supplier has fewer than 3 such variances in 90 days | AP clerk |
| Unit price vs PO | Under 1% and under $50 a line | AP clerk |

Every word matters:

- "And", not "or". 2% of a 40,000 USD line is 800 USD. Small in percent, real money.
- "Under" means strictly under. Exactly 2% goes to a person.
- "Fewer than 3 in 90 days". One short shipment is an accident. The fourth in a quarter is a habit, and a person should see the pattern.
- "$200" for a supplier who bills in yuan. Dongguan Brightway invoices in CNY, so the limit needs a rate. Real rates come on day 18. Today a fixed 7.1250 CNY per USD sits behind a rate interface, and every run records that it was a stub.

## The running example

SHP-1042, one 40HC, two POs, both FOB Shenzhen (Yantian):

| PO line | Ordered | Counted | Damaged | Billed | Price |
| --- | --- | --- | --- | --- | --- |
| PO-1042/1 OAK-SIDE-NAT | 240 | 240 | 3 | 240 | 48.50 USD |
| PO-1042/2 LAMP-CER-SAGE | 100 | 95 | 0 | 100 | 22.00 USD |
| PO-1043/1 THROW-LIN-130 | 400 | 400 | 0 | 400 | 68.00 CNY |
| PO-1043/2 THROW-LIN-150 | 200 | 203 | 0 | 200 | 85.50 CNY |

Both invoices agree with their POs on every unit price. Day 2 checked that. So the running example has no price variance, and I'm not going to invent one for it. The price rule is tested on altered copies of the Foshan invoice instead.

What the match decides:

| Line | Variance | Verdict | Pay |
| --- | --- | --- | --- |
| Oak tables | None | `matched` | 11,640.00 USD |
| Lamps | 5 short, 110.00 USD, 5.00% | `short`: 5% is not under 2% | 2,090.00 USD, 110.00 disputed |
| Throws 130 | None | `matched` | 27,200.00 CNY |
| Throws 150 | 3 over, 256.50 CNY = 36.00 USD, 1.50% | `matched`: under 2%, under $200, first one | 17,100.00 CNY |

Two of those need a word.

**The 3 crushed tables are not a short.** Under FOB the risk passed to us when the tables were loaded on board in China. The factory delivered 240. What happened at sea or on the dock is a claim on our cargo insurance or the carrier, and day 11 already raised it for ops. If the match counted them as missing, the AP clerk would chase Foshan for damage Foshan isn't responsible for. Under DAP or DDP the seller carries the risk to our door, and the same 3 tables would count as not delivered. The engine reads the Incoterm from the PO.

**The 3 extra throws are kept at no supplier cost.** We could pay for them, but nobody billed them, and paying unbilled units invites a second invoice for the same goods. We could send them back, but shipping 3 throws to Dongguan costs more than they are worth. So the invoice is paid for 200, the 3 go into stock, and the result records `acceptedUnbilled: 3`. On day 14 the 203 throws carry 17,100.00 CNY of supplier cost between them. If Brightway bills them later, that invoice line is matched like any other and the over disappears.

The lamps are the case that matters. Because the 70% balance went out against the B/L copy, there is nothing left to hold back. The 110.00 USD has to come back as a debit note or a credit on the next PO. That's tomorrow. Today the match makes sure it's found, valued, and in front of the right person.

## What I built

![TrueMargin day 12](../diagrams/day12-three-way-match.png)

```
Cin7 poll Lambda (day 11)    stores the receipt, then PutEvents "Receipt stored" per PO
  -> EventBridge default bus rule: source truemargin.receiving + detail-type
       -> Match on receipt Lambda    2 retries, 1 hour; then the SQS dead-letter queue
            Aurora               PO lines, current receipts, invoice lines
            matching.*           runs, one current result per line, variances
            ops.exception        anything outside tolerance, for the AP clerk
AP clerk -> GET /matches/{poNumber}    the current result
         -> POST /matches/{poNumber}   run the same match now
```

New code:

- `truemargin/matching/tolerance.py`: the decision-rights numbers as one frozen dataclass, and the two verdicts.
- `truemargin/matching/rates.py`: the rate interface and the fixed stub until day 18.
- `truemargin/matching/engine.py`: one PO line against its receipts and invoices, in pure Python.
- `db/matching_repo.py`: gathers the three documents, stores what changed, raises and clears exceptions.
- `db/migrations/V011__matching.sql`: `matching.match_run`, `match_result`, `variance`, `line_policy`.
- `lambdas/match/handler.py` and additions to `truemargin_stack/receiving.py`: the rule, the dead-letter queue, two Lambdas and two routes.
- The day 11 poll now publishes an event when it stores a receipt.

## How it works (follow the numbers)

1. The Cin7 poll stores a receipt and puts one `Receipt stored` event on the default bus for each PO it touched, before it moves its cursor.
2. A rule matches the source and detail-type and invokes the match Lambda. After 2 failed retries, or an hour, the event goes to the dead-letter queue.
3. The Lambda locks the PO and reads its lines, the current receipt versions per SKU, and every invoice line billed against it.
4. Each line is judged against the tolerances. Changed results are stored as new versions. Anything outside tolerance becomes an exception for the AP clerk.
5. The AP clerk calls `GET` or `POST /matches/PO-1042` with SigV4.
6. The HTTP API checks IAM and invokes the match API Lambda.
7. It reads the current result, or runs the same match. If nothing changed, nothing is written.

## The key code

### Under 2% means the exact fraction

```python
def under_percent(diff: int, basis: int, max_bp: int) -> bool:
    """diff / basis < max_bp / 10000, exactly, in integers."""
    if diff < 0 or basis < 0:
        raise ValueError("difference and basis are magnitudes")
    if basis == 0:
        return diff == 0
    return diff * 10_000 < max_bp * basis
```

No floats and no division. 5 lamps of 100: `50,000 < 20,000` is false, so it's outside. 3 throws of 200: `30,000 < 40,000` is true. The limits come from one place:

```python
@dataclass(frozen=True)
class QuantityRule:
    max_bp: int = 200                 # strictly under 2% of the line
    max_usd_minor: int = 20_000       # strictly under 200.00 USD
    max_recent: int = 3               # the supplier has fewer than 3 such variances ...
    window_days: int = 90             # ... in the 90 days before this one
```

Every run stores these values in `matching.match_run.tolerances`. When the AP clerk asks why the throws went through in November, the answer is in the row, not in whatever the code says next year. A unit test reads the decision-rights table in PLAN.md with a regex and fails if the two drift apart.

### Short is valued at what we were billed, over at what we agreed

```python
        elif basis < invoiced:
            short = invoiced - basis
            variances.append(quantity_variance(
                "quantity_short", short, invoiced, at_billed_price(short), as_of,
                f"{basis} received against {invoiced} billed, receiving closed: billed for {short} that never arrived"))
            payable_qty = basis
        elif basis > invoiced:
            over = basis - invoiced
            v = quantity_variance(
                "quantity_over", over, invoiced, at_po(over), as_of,
                f"{basis} received against {invoiced} billed: {over} more than the factory billed, worth "
                f"{Money(at_po(over), cur)} at the PO price")
            variances.append(v)
            payable_qty = invoiced
            if v.within_tolerance:
                accepted_unbilled = over
                notes.append(f"pay the invoice for {invoiced}; the {over} extra go into stock at no supplier cost")
```

`basis` is the count, minus damaged units only under D terms. Two branches above this one handle the open cases: nothing counted yet is `awaiting_receipt`, and fewer counted while Cin7 still has receiving open is `partial`. The short only exists once the PO is closed. A partial receipt of 60 lamps, then 35 more, is `partial` after the first and `short` by 5 after the second, dated by the last count.

The short uses the billed price because that's what we were charged for units that never came. The over uses the PO price because nobody billed those units, so the PO says what they would have cost.

### The same inputs write nothing

```python
        hdr = _header(tx, po_number, lock=True)
        planned = plan(tx, hdr, rates, tol)
        run_hash = _run_hash(planned)
        last = tx.execute("""SELECT id, inputs_hash FROM matching.match_run WHERE po_number = :p
                             ORDER BY id DESC LIMIT 1""", {"p": po_number})
        if last and last[0]["inputs_hash"] == run_hash:
            return {"poNumber": po_number, "runId": last[0]["id"], "outcome": "unchanged", "linesChanged": 0,
                    "exceptionsRaised": [], "exceptionsCleared": [], "lines": _line_summaries(tx, po_number)}
```

Each line's inputs (PO line, receipt versions, invoice lines, tolerances, the rate source) are hashed. The run hash is over every line's hash. EventBridge delivers at least once, and day 11's poll sees the same receipt again every 30 minutes. Both are now one read and no writes.

`_header` locks the PO row with `FOR UPDATE OF p`. Two deliveries of the same event can't both decide that nothing has been stored yet.

When something did change, only the changed lines get a new result. The old one stays, marked `is_current = false` with `superseded_by` pointing at the new one.

### Publish before the cursor moves

```python
    events = [{"poNumber": po, "taskIds": sorted({r["taskId"] for r in out["receipts"] if r["poNumber"] == po}),
               "closed": po in out["closed"], "polledAt": now.isoformat()} for po in sorted(touched)]
    events = [e for e in events if e["taskIds"] or e["closed"]]      # a draft count alone changes nothing
    if publish and events:
        publish(events)
    out["published"] = [e["poNumber"] for e in events] if publish else []
    receiving_repo.set_cursor(db, SYSTEM, STREAM, now)
```

If `PutEvents` refuses an entry, `publish` raises, the poll fails and the cursor stays. The next poll asks Cin7 for the same purchases and publishes again. A lost event would mean a receipt nobody matched until someone thought to ask.

Why EventBridge and not a direct call? The poll's job is Cin7: rate limits, a cursor, a 300-second timeout. A match bug shouldn't stop receipts from being stored. And the match isn't the last thing that cares about a receipt. Day 13's debit note and day 14's stock valuation can add a rule without touching the poll. The poll's role may put events on the default bus only with `events:source` set to `truemargin.receiving`.

### One exception per variance, however often it runs

```python
        ON CONFLICT (exception_key) DO UPDATE
            SET status = 'open', title = EXCLUDED.title, amount_minor = EXCLUDED.amount_minor,
                currency = EXCLUDED.currency, document_id = EXCLUDED.document_id, evidence = EXCLUDED.evidence
            WHERE ops.exception.status = 'open'
               OR (ops.exception.status = 'resolved' AND ops.exception.evidence ? 'clearedByMatch')
```

The key is `match:PO-1042:2:quantity_short`. A re-run updates the open exception in place. If the warehouse finds the 5 lamps and corrects the count, the next match clears it, with `clearedByMatch` in the evidence. If they turn out to be missing after all, the same exception reopens with the same id. One a person closed is never touched.

The variance key, `PO-1042:2:quantity_short`, stays the same across re-runs. That's what day 13's debit note will hang on.

## The gotcha: the percent you show is not the percent you judge

The result shows a percentage for each variance, in basis points, rounded half-even: 500 for the lamps, 150 for the throws.

My first test for that rounding expected 50 units out of 1,000,000 to show as 1 basis point. It showed 0. Half a basis point rounds to the even neighbour, and that's 0. The test was wrong, not the code. But it made me look at what else used that rounded number.

Take 499 short out of 25,000. That's 1.996%. Rounded to basis points it's 200, and on screen it reads 2.00%. If the decision used the displayed number, `200 < 200` is false, and a line that is under 2% goes to a person. Round the other way and 2.004% shows as 2.00% too, and `<=` would let it through.

So the display and the decision are two functions. `percent_bp` rounds for people. `under_percent` compares `diff * 10_000` with `max_bp * basis` in integers and never rounds at all. A test checks that 499 of 25,000 is under 2%, and a Hypothesis test checks `under_percent` against Python's `Fraction` for any difference, basis and limit.

The same goes for the dollar limit on yuan lines. 1,425.00 CNY at 7.1250 is exactly 200.00 USD, so it goes to a person. 1,424.92 CNY is 199.99 USD, so it doesn't. Both conversions are tests, and so is the 200.00 USD boundary.

## Testing it without AWS

625 tests now, 81 new:

- Tolerances (42 unit tests, several with Hypothesis): the exact fraction against `Fraction`, exactly 2%, exactly 200.00 USD, exactly 1%, the 1,425.00 CNY boundary, payable never above received or billed, payable plus disputed always equal to the invoice, and the PLAN.md table read with a regex.
- On a real Postgres (31 tests): pass 1 matches the oak tables and raises one exception for the lamps, owned by the AP clerk, with the invoice's document id and the evidence. After pass 1 the throws are `awaiting_receipt`. Pass 2 accepts the 3 extra throws. Totals per currency: PO-1042 invoiced 13,840.00 USD, payable 13,730.00, disputed 110.00. Running the match again writes nothing. A repost of the same receipt writes nothing. A recount becomes version 2. A cleared exception reopens with the same id; a closed one is left alone. Partial receipts, two-way lines, a lamp price of 22.40 (outside: 40.00 USD, 1.82%) and 22.01 (inside), a carton charge billed but never ordered, and a supplier with 3 earlier variances, where the 3 extra throws go to a person.
- Infra (8 tests): the poll may `PutEvents` only with its own source, the rule's pattern, retries and dead-letter queue, the queue encrypted and TLS only, the match Lambdas on the Data API only, the routes behind IAM.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
aws lambda invoke --function-name truemargin-cin7-poll out.json
awscurl --service execute-api "$API_URL/matches/PO-1042"
awscurl --service execute-api -X POST "$API_URL/matches/PO-1043"
```

Day 11's setup comes first: the Cin7 secret filled in, and the two POs entered in the Cin7 Core trial. Days 1 to 4's POs, invoices and packing lists must already be in.

What you should see:

| You try | What should happen |
| --- | --- |
| Receive PO-1042 in Cin7, invoke the poll | One `Receipt stored` event. The rule fires once. Oak tables `matched`, with a note that the 3 damaged are a claim on our insurer. Lamps `short`: 5, 110.00 USD, 5.00%. One exception, `match:PO-1042:2:quantity_short`, for the AP clerk |
| `GET /matches/PO-1042` | `matched: false`. Invoiced 13,840.00 USD, payable 13,730.00, disputed 110.00 |
| Invoke the poll again, nothing changed | The event goes out again. The match returns `unchanged`. No new rows, no new exception |
| `POST /matches/PO-1043` before receiving it | Both throw lines `awaiting_receipt`, no exception |
| Receive PO-1043, invoke the poll | THROW-LIN-150 `matched` with a `quantity_over` variance of 3, 256.50 CNY, 36.00 USD, 1.50%, inside tolerance. `acceptedUnbilled: 3`. PO-1043 payable 44,300.00 CNY |
| Correct the pass 1 task in Cin7 (5 more lamps into `A-05`), invoke the poll | Lamp result version 2, `matched`. The exception is `resolved`, with `clearedByMatch` in its evidence |

[Image: matches-api.png - GET /matches/PO-1042 with the lamp line short and the totals]

[Image: exception-row.png - the match.quantity_short row in ops.exception]

[Image: rule-metrics.png - TriggeredRules for truemargin-receipt-stored in CloudWatch]

Cost: EventBridge custom events are 1.00 USD per million. This is a few a day. Two more Lambdas, invoked a few times a day. The dead-letter queue costs nothing while it's empty.

## Close

The PO says what we agreed. The receipt says what came. The invoice says what they want. Today every line has one answer: what to pay, what's disputed, and who has to look.

Tomorrow the 5 missing lamps become a debit note. The system drafts it, a person decides, and the 110.00 USD comes back as a credit on the next PO.

What's the smallest variance your team still chases by hand?
