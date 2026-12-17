# What Arrived Is a Fact. What Was Invoiced Is a Claim - Cin7 Core, EventBridge Scheduler and a Hash

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet, and the Cin7 responses are hand-written fixtures, not live captures. Run scripts/live_cin7.py against a Cin7 Core trial first and compare. Then deploy day 11, fill in the secret, receive the two POs in the trial, check the "What you should see" table against what you get, and take the screenshots marked Image.]

On 24 November a forklift driver in Newark counts 240 oak side tables off a container. Three cartons are crushed. They go to a bin called `QUARANTINE`. Then 95 lamps go to bin `A-04`.

The invoice for those lamps says 100.

This is day 11 of TrueMargin, a 30-day build of an importer's back office on AWS. The container SHP-1042 has landed. Today the warehouse tells us what actually arrived, and the system holds it against what the factories said they sent.

## What the warehouse knows that accounting doesn't

Oakline Home doesn't run its own warehouse. Harborview 3PL in Newark does the receiving, in Cin7 Core. When a container arrives, their team counts each carton into stock against our purchase order and books every count into a bin.

Four numbers matter for each item:

| Number | Where it comes from | In the running example (lamps) |
| --- | --- | --- |
| Stated | The packing list and invoice: what the factory says it sent | 100 |
| Packed | Cartons x units per carton on the packing list (day 3) | 19 x 5 = 95 |
| Received | What the warehouse counted in | 95 |
| Damaged | Received, but booked into a damage bin | 0 |

Accounting only ever sees the first one. The invoice is a claim. The count on the dock is a fact.

The packing lists are our ASN, the advance shipping notice: what is on its way. Receiving against an ASN means every difference has a name:

| Difference | What it usually means | Whose problem |
| --- | --- | --- |
| Received < packed | Cartons lost or stolen between the factory and our dock | Ours to claim, under FOB |
| Packed < stated | The factory packed fewer than it billed | The supplier's, whatever the Incoterm |
| Received > stated | The factory sent extra | A tolerance call: pay for it or not |
| Units in a damage bin | Crushed, wet, broken | Depends on who held the risk |

The last row is where Incoterms come back. Our POs are FOB (day 1). The risk passed to us when the goods were loaded on board in China. So three crushed tables are not the factory's problem. They are a claim on our cargo insurance or the carrier, and the clock is short. Under US carriage of goods by sea rules, damage that isn't obvious at delivery should be notified in writing within 3 days. A debit note to Foshan would be the wrong letter to the wrong company.

## The running example

SHP-1042 is one 40HC with two POs. The 3PL receives it in two passes:

| Pass | Date | PO | Item | Stated | Packed | Received | Damaged |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 2026-11-24 | PO-1042 | OAK-SIDE-NAT | 240 | 240 | 240 | 3 |
| 1 | 2026-11-24 | PO-1042 | LAMP-CER-SAGE | 100 | 95 | 95 | 0 |
| 2 | 2026-11-25 | PO-1043 | THROW-LIN-130 | 400 | 400 | 400 | 0 |
| 2 | 2026-11-25 | PO-1043 | THROW-LIN-150 | 200 | 200 | 203 | 0 |

What that gives us:

- 3 tables damaged, 145.50 USD at the PO price. Ours to claim, today.
- 5 lamps never packed, 110.00 USD. The factory shipped short and billed full. That's 5%.
- 3 extra throws, 256.50 CNY. That's 1.5%.

And one thing that is not a problem but looks like one: on 25 November Cin7 returns the pass 1 receipt again. Its `LastUpdatedDate` has moved, because put-away touched it, and the lines come back in another order. Nothing that was counted changed. It must be stored once.

## What I built

![TrueMargin day 11](../diagrams/day11-warehouse-receiving-with-cin7-core.png)

```
EventBridge Scheduler        rate(30 minutes), its own role
  -> Cin7 poll Lambda        reads the API key from Secrets Manager on every run
       Cin7 Core API v2      purchaseList?UpdatedSince, then advanced-purchase?ID
                             60 calls a minute; on a 429, wait and try again
       inventory.receipt     one row per receipt version, fingerprinted by SHA-256
       ASN check             current receipts against the packing lists, per PO and SKU
       ops.exception         damage raised at once, for ops
Clerk or ops -> GET /receiving/{shipmentRef}   stated, packed, received, damaged, findings
```

New code:

- `integrations/cin7/client.py`: the Cin7 Core client. Header auth, paging, a 60-a-minute window, 429 and 5xx handling. JSON numbers come back as `Decimal`.
- `integrations/cin7/receipts.py` and `poll.py`: turn a purchase into receipts, and run one poll.
- `truemargin/receiving/receipt.py`: a receipt, its lines, damage by bin, and its content hash.
- `truemargin/receiving/asn.py`: receipts against the packing lists, and who owns each finding.
- `truemargin/inventory/stock.py`: stock on hand per bin, for day 15.
- `db/migrations/V007__receiving.sql`: receipts, receipt lines, findings, the poll cursor, and the exception queue if day 5 hasn't made it yet.
- Two Lambdas and `truemargin_stack/receiving.py` for the secret, schedule and route.
- `scripts/live_cin7.py`: a read-only run against a real Cin7 account.

## How it works (follow the numbers)

1. Every 30 minutes, EventBridge Scheduler invokes the poll Lambda.
2. The Lambda reads the account id and application key from one Secrets Manager secret. If they are still the placeholder, it stops and returns `not_configured`.
3. It asks Cin7 for purchases changed since the last poll, minus 15 minutes of overlap. For each of ours with stock received, it fetches the purchase's stock received tasks. It never sends a 61st call inside a minute, and waits when Cin7 says 429.
4. Each receipt is stored once. Same fingerprint as before: a sighting. A different one: a new version, and the old one stays.
5. For each shipment touched, the ASN check runs from what is stored. Findings replace that shipment's rows. Damage goes to `ops.exception` straight away.
6. The AP clerk or ops calls `GET /receiving/SHP-1042` (IAM auth).
7. The receiving Lambda reads Aurora and writes nothing.

## The key code

### The fingerprint leaves out what the warehouse system changes by itself

```python
    def canonical(self) -> dict:
        """What the receipt says, with nothing the warehouse system changes by itself."""
        return {
            "source": self.source, "task_id": self.task_id, "purchase_id": self.purchase_id,
            "po_number": self.po_number, "warehouse": self.warehouse,
            "received_on": self.received_on.isoformat(),
            "counts": sorted([c.sku, c.bin, c.batch, c.quantity] for c in self.counts),
        }

    @property
    def content_hash(self) -> str:
        blob = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()
```

`LastUpdatedDate` is not in it. Neither are product names or the order of the lines. If they were, every repost would look like a recount. The bin is in it: moving 3 tables from `A-01` to `QUARANTINE` is a real change, and a test checks it changes the hash.

### Same hash: a sighting. Different hash: version 2

```python
            if cur and cur[0]["content_hash"] == h:
                tx.execute("""
                    UPDATE inventory.receipt SET times_seen = times_seen + 1, last_seen_at = :seen,
                           external_updated_at = coalesce(:upd, external_updated_at)
                    WHERE id = :id""", {"id": cur[0]["id"], "seen": seen, "upd": r.external_updated_at})
                return Saved(cur[0]["id"], r.task_id, cur[0]["version"], "duplicate")
            version = cur[0]["version"] + 1 if cur else 1
```

`cur` is the current version, read with `FOR UPDATE` in the same transaction. Two polls racing for the same receipt still store one version. The second either waits on that lock, or hits the unique index on a brand new receipt and reads again.

Why not overwrite in place? Because the damage exception was raised from version 1. If the warehouse later corrects the count, the person handling the claim should see both numbers, not just the new one.

### 60 calls a minute, shared with people we can't see

```python
            if r.status == 429:
                if attempt == self.max_retries:
                    raise RateLimited(f"GET {path}: still rate limited after {attempt + 1} tries")
                # Someone else on the account (another app, a person's export) may share the window.
                self._sleep(_retry_after(r.headers, default=60.0))
                self._calls.clear()
                continue
```

The client already counts its own calls and waits before the 61st. But the limit is per Cin7 account, and the account is the 3PL's. Their staff and their other apps spend from the same 60. So a 429 can arrive on our first call. Then we wait for `Retry-After`, or a full minute if Cin7 doesn't send one.

The application key never reaches a log. `Credentials` hides it in its `repr`, a broken secret raises an error that doesn't echo it, and the Lambda logs only the account id.

### No short until the PO is closed

```python
        if damaged:
            claim = ("a claim on our cargo insurance or the carrier, not a debit to the supplier" if ours
                     else "a claim against the supplier")
            findings.append(Finding(
                "damaged", po, sku, damaged, percent_bp(damaged, stated), money(damaged), "ops", True,
                f"{damaged} of {received} {sku} received damaged into a damage bin. {why}, so this is {claim}. "
                f"Note it on the delivery receipt and notify within {CLAIM_NOTICE_DAYS} days"))
        if not closed:
            continue                    # a short after pass 1 of 2 is not a short
```

After pass 1, PO-1043 has 0 throws received. That isn't a 100% short. The throws are still in the container. So quantity findings wait until Cin7 marks the purchase received. Damage doesn't wait: the notice clock started when the truck was unloaded.

`ours` comes from the Incoterm on the PO. FOB, CIF, EXW: the risk was ours before the goods reached Newark. DAP or DDP: the seller carried it, and the same 3 tables become a claim against the supplier.

Who gets what:

| Finding | Owner | Exception today |
| --- | --- | --- |
| `damaged` | ops | Yes |
| `short_in_transit` (received < packed) | ops | Yes |
| `not_on_asn` | ops | Yes |
| `short_packed` (packed < stated) | AP clerk | No, day 12 decides |
| `over` | AP clerk | No, day 12 decides |

The lamp short and the throw over are money questions. Day 12's three-way match and its 2% rule decide them. Today they are recorded with their amounts and nobody is paged.

## The gotcha: a constraint that forbids its own update

A receipt has `is_current` and `superseded_by`. My first version of the table said they must agree:

```sql
CHECK (is_current = (superseded_by IS NULL))
```

It reads well. It also makes a correction impossible to save.

There is a partial unique index that allows one current version per Cin7 task. So the old row has to stop being current before the new one goes in. But `superseded_by` needs the new row's id, and that id doesn't exist until the insert. For one statement, the old row is not current and not superseded yet. The check rejects exactly that state.

Postgres can defer foreign keys and unique constraints to commit time. It can't defer a CHECK, and it can't defer a partial unique index. So the order is forced: stop being current, insert, then point at the new row. The check now says only what must always hold:

```sql
CHECK (superseded_by IS NULL OR NOT is_current)
```

A current row is never superseded. A non-current row may not have its pointer yet, for the length of one transaction. The test for a changed repost runs that sequence on a real Postgres, three versions deep.

## Testing it without AWS

353 tests now, 80 new:

- The Cin7 client against recorded exchanges: base URL, both auth headers, `UpdatedSince` in UTC, paging until `Total`, an empty page, numbers as `Decimal`.
- A 429 that waits 60 seconds, a `Retry-After` that is honoured, giving up after 4 retries, 5xx backoff, the 61st call inside a minute waiting, a 401 that doesn't echo the key.
- Quantities (Hypothesis): any whole count reads back; floats, fractions and negatives are refused.
- The hash (Hypothesis): any line order and any `LastUpdatedDate` give the same hash; any changed count gives a different one.
- The ASN check: pass 1, pass 2, damage under FOB and under DDP, cartons lost in transit, an item nobody announced. Hypothesis checks that the findings account for every unit.
- On a real Postgres: poll 1 stores pass 1, skips the draft count and ignores a PO we never issued. Poll 2 waits out a 429 and stores the repost once. Running poll 2 again changes nothing but the sighting count. A changed repost becomes version 2. A closed exception is never reopened. The cursor only moves when a poll finishes.
- Infra: the secret's value is not in the template or the Lambda's environment, the poll can read only its own secret, the schedule's role can invoke only the poll, timeouts, and the route behind IAM.

The Cin7 fixtures follow the field names in Cin7 Core's v2 API reference, but I wrote them by hand. I haven't run this against a real Cin7 account yet. `scripts/live_cin7.py` does that against the 14-day trial, read only, and records the responses without the auth headers, so they can replace the fixtures.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
CIN7_ACCOUNT_ID=... CIN7_APPLICATION_KEY=... python3 scripts/live_cin7.py --days 7 --record /tmp/cin7
npx cdk deploy --all
aws secretsmanager put-secret-value --secret-id truemargin/cin7-core --secret-string file://cin7.json
aws lambda invoke --function-name truemargin-cin7-poll out.json
awscurl --service execute-api "$API_URL/receiving/SHP-1042"
```

`cin7.json` is `{"account_id": "...", "application_key": "..."}`. In the trial, enter PO-1042 and PO-1043 as purchases with those order numbers, and receive them into bins as in the running example, with the 3 damaged tables into `QUARANTINE`. Day 3's POs, packing lists and booking must already be in.

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke the poll before filling the secret | `{"status": "not_configured"}`, no calls to Cin7 |
| Receive PO-1042 in Cin7, then poll | One receipt, version 1. PO-1042 `received`. Findings `short_packed` LAMP-CER-SAGE (5, 110.00 USD) and `damaged` OAK-SIDE-NAT (3, 145.50 USD). One exception, for ops |
| Poll again with nothing changed | Outcome `duplicate`, `timesSeen` 2, no new rows, no new exception |
| Receive PO-1043, then poll | Second receipt. Finding `over` THROW-LIN-150 (3, 1.5%, 256.50 CNY) |
| Correct the pass 1 receiving task in Cin7 (one more table into `QUARANTINE`), then poll | Version 2 of the pass 1 receipt, version 1 kept. The same exception, now 4 tables and 194.00 USD |
| `GET /receiving/SHP-1042` | Four SKUs with stated, packed, received, damaged and accepted, three findings, every receipt version |

[Image: receiving-api.png - GET /receiving/SHP-1042 with the four SKUs and three findings]

[Image: receipt-versions.png - a query of inventory.receipt showing version, is_current and times_seen]

[Image: scheduler.png - the truemargin-cin7-poll schedule in the EventBridge Scheduler console]

Cost: one schedule firing 48 times a day, 48 short Lambda runs, one secret at about 0.40 USD a month. The Cin7 trial is free for 14 days.

## Close

The invoice says what the factory wants paid for. The warehouse says what arrived. Today the system reads the warehouse, keeps each receipt once, and puts every difference in front of the person who can act on it.

Tomorrow the three numbers meet: PO, receipt, invoice. The lamps are 5% short against a 2% rule. The throws are 1.5% over. One gets paid as billed, and one doesn't.

How long does it take your warehouse to tell accounting a carton arrived damaged?
