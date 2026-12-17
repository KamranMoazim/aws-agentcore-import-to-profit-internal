# Every Event in the Container's Life Is a Journal Entry - Posting Rules as Data with EventBridge, SQS and Aurora PostgreSQL

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 17, put the eight events, check the trial balance and the "What you should see" table, and take the screenshots marked Image.]

Container SHP-1042 is received at the warehouse on Dec 2, and the receipt event is delivered twice. EventBridge and SQS both deliver at least once, so that's normal.

In my first version, the second delivery ran the receipt rule again. By then the goods were in the warehouse and Goods in transit was empty, so the rule decided the loading hadn't posted yet and sent the event back to wait. It would have waited for an hour, landed in the dead-letter queue, and paged someone about a container that was already on the shelves.

A test caught it. The fix is one line of order: look the event up before running the rule.

This is day 17 of TrueMargin, a 30-day build of an importer's back office on AWS. Day 16 built a ledger that refuses anything that doesn't add up. Today the entries stop being typed. Every business event in the container's life, from the deposit to the last freight bill, posts its own journal entry through a rule that an accountant can read.

## Where the money sits while the goods move

An importer pays for goods long before it can sell them, and the bills for getting them here arrive after they're sold. In between, the cost moves through four places:

| Stage | Account | What it means |
| --- | --- | --- |
| Deposit paid | 1200 Supplier deposits | A prepayment. The goods aren't Oakline's yet |
| Loaded on board in Yantian | 1300 Goods in transit | Under FOB, title passes here (day 1). The deposit and the balance owed become the goods |
| Departure | 2100 / 2110 Accrued freight, duty | Freight and duty are owed now, but nobody has billed them. Estimate them, so the goods carry their cost |
| Received | 1310 Inventory | In the warehouse at landed cost: goods plus freight, duty, MPF and HMF |

Two ideas do most of the work:

- **Accrual.** Book a cost when it's incurred, not when the bill arrives. Bluewater Freight bills SHP-1042 on Dec 28, three weeks after the first lamps are sold. Without the $4,200.00 estimate at departure, those first sales would look $4,200.00 more profitable than they were.
- **Clearing the accrual.** When the bill comes, the estimate comes off and the real amount is owed. The difference between them is a variance, and it belongs to the goods.

## The running example, as events

SHP-1042 carries two POs from day 1: PO-1042 from Foshan Lianyi (USD) and PO-1043 from Dongguan Brightway (CNY). Eight events, eight entries:

| Date | Event | Debit | Credit |
| --- | --- | --- | --- |
| Sep 5 | Deposit Paid, PO-1042 | 1200 Deposits 4,152.00 | 1000 Cash 4,152.00 |
| Sep 8 | Deposit Paid, PO-1043 | 1210 Deposits - CNY 1,865.26 (CNY 13,290.00) | 1000 Cash 1,865.26 |
| Oct 28 | Loaded On Board, B/L BWFSZX26100817 | 1300 Goods in transit 13,840.00 + 6,196.27 | 1200 4,152.00, 1210 1,865.26, 2000 AP 9,688.00, 2010 AP - CNY 4,331.01 (CNY 31,010.00) |
| Oct 28 | Costs Accrued | 1300 Goods in transit 9,894.45 | 2100 Freight 4,200.00, 2110 Duty 5,694.45 |
| Oct 30 | Balance Paid, PO-1042 | 2000 AP 9,688.00 | 1000 Cash 9,688.00 |
| Nov 27 | Entry Summary Filed, KCB-2611274 | 2110 5,694.45, 1300 27.73 | 2000 AP 5,722.18 (to the broker) |
| Dec 2 | Goods Received | 1310 Inventory 29,848.45, 1320 Claims 110.00 | 1300 Goods in transit 29,958.45 |
| Dec 28 | Freight Billed, BWF-INV-26-4471 | 2100 4,200.00, 1310 285.00 | 2000 AP 4,485.00 |

A few rows are worth a second look:

- **The loading** moves each deposit at what it cost. CNY 13,290.00 cost $1,865.26 on Sep 8, so that's what leaves 1210, whatever the rate is on Oct 28. The yuan still owed (CNY 31,010.00) is booked at the rate on the invoice date. PO-1043's goods in transit are the two together: $6,196.27.
- **The entry summary** came in $27.73 over the duty estimate. The goods were still on the water, so the $27.73 goes to Goods in transit and rides into inventory with the receipt.
- **The receipt** moves everything in transit, estimates and variance included. Five LAMP-CER-SAGE weren't in the cartons (day 3), so $110.00 becomes a claim on Foshan instead of inventory.
- **The freight bill** arrives after the receipt. It was $285.00 over the estimate, and the goods are in the warehouse now, so the $285.00 goes to Inventory. Some of those lamps are already sold; day 19 moves the sold share to cost of goods sold.

After all eight, the trial balance:

| Account | Balance |
| --- | ---: |
| 1000 Cash - Mercury | -15,705.26 |
| 1310 Inventory | 30,133.45 |
| 1320 Supplier claims | 110.00 |
| 2000 Accounts payable | 10,207.18 |
| 2010 Accounts payable - CNY | 4,331.01 (CNY 31,010.00) |
| 1200, 1210, 1300, 2100, 2110 | 0.00 |

Every holding account ends at zero. Cash is negative because there's no opening balance yet. AP is the broker's $5,722.18 and Bluewater's $4,485.00. The yuan balance to Brightway isn't paid yet: day 18 pays it, at a different rate.

The freight, duty and yuan figures are stand-ins. Days 8 to 10 produce the real estimates, and day 18 brings real exchange rates.

## Posting rules are data

The first version had a function per event that built its entry. Seven functions, seven places to get a side wrong, and no list an accountant could check.

Now each rule is a row: which lines, on which side, filled with which computed amount.

```python
Rule("Loaded On Board", "{shipment_ref} loaded on board, B/L {bl_number}: title passes (FOB)", "on_board_date",
     _loaded, (
    L("transit", "debit", "transit", each="pos", memo="Goods in transit"),
    L("deposits", "credit", "deposit", currency="currency", each="pos", memo="Deposit applied"),
    L("payables", "credit", "payable", currency="currency", each="pos", memo="Balance owed against the B/L"))),
```

A role names an account per currency: `payables` is 2000 for a USD PO and 2010 for a yuan one. `each="pos"` repeats the line per PO on the B/L. The side `variance` is a debit when the bill is over the estimate and a credit when it's under. The only code per rule is the arithmetic that fills the template, such as reading what the deposit cost.

The EventBridge rule's detail-types come from the same table: `sorted(RULES)`. Adding a rule routes its events in the same change.

## What I built

![TrueMargin day 17](../diagrams/day17-every-event-is-a-journal-entry.png)

- **`truemargin/posting.py`**: the seven rules, the templates, and a pure `Journal` that runs a list of events with no database. The tests use it as the reference.
- **Migration V008**: `event_hash` on `journal_entry`, an index on the entry's source, and `ops.exception`, the controller's inbox.
- **`db/posting_repo.py`**: posts one event in one transaction, with an advisory lock.
- **Posting Lambda**, fed by an SQS queue that an EventBridge rule fills.

## How it works (follow the numbers)

1. A module puts a business event on the default bus: source `truemargin`, a detail-type such as `Goods Received`, and a stable `event_id` in the detail (the B/L number, the bill number, the payment reference).
2. The rule matches the seven detail-types and sends the event to the `truemargin-posting` queue.
3. The Lambda reads one message at a time.
4. In one transaction, it takes the posting lock, looks the event up by key, reads what the rule needs from the books, fills the template, and posts.
5. If an earlier event hasn't posted yet, the message goes back to the queue and is tried again three minutes later, for about an hour.
6. If the event can never post (a missing field, a reused event ID), it becomes one row in `ops.exception` and is not retried.
7. The controller works that inbox (module 5 builds it out).

## The key code

### Events wait for what they depend on

Events can arrive in any order. EventBridge and SQS don't promise order, and a retry can put an old event behind a new one. So each rule waits for what it reads:

| Event | Waits until |
| --- | --- |
| Loaded On Board | Each PO's deposit (from the PO terms, on the event) is on the books |
| Goods Received | The loading and the departure estimate have posted |
| Entry Summary Filed, Freight Billed | The departure estimate they clear has posted |
| Balance Paid | The payable it pays exists |

Waiting is an exception the handler turns into a partial batch failure:

```python
try:
    posted = posting_repo.post_event(db, event)
except posting.NotReady as e:
    return "waiting"
```

```python
if handle(db, json.loads(record["body"])) == "waiting":
    failures.append({"itemIdentifier": record["messageId"]})
return {"batchItemFailures": failures}
```

With batch size 1 and `ReportBatchItemFailures`, only that message goes back. A test puts all eight events in reverse order and ends at the same balances as the right order.

### One posting at a time

Two events about one shipment, a receipt and a freight bill, can arrive in the same second. Both read Goods in transit, both post, and one of them used a number that was already gone. Postgres has a lock for this that needs no table:

```python
with db.transaction() as tx:
    tx.execute("SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(:k))", {"k": "ledger.posting"})
```

It's released at commit or rollback. I considered reserved concurrency of 1 on the Lambda instead, but a new account must keep 10 unreserved, and the quota on new accounts can be that low.

### Clear the accrual, don't reverse it

My first freight bill reversed the departure estimate and posted the actual. That works while the goods are on the water. After the receipt, the reversal credits Goods in transit, which is already empty, and the books show negative goods in transit for a container that's in the warehouse.

Clearing works in both cases. Debit the accrual, owe the bill, and put the difference wherever the goods are now:

```python
accrued = facts.balance("2100", shipment_ref=shipment_ref)
cleared = accrued if final else Money(min(accrued.minor, actual.minor), "USD")
variance = actual - cleared
stock = "inventory" if facts.posted("Goods Received", shipment_ref) else "transit"
```

A drayage bill that isn't the final one clears only what it covers. The final bill clears the rest.

## The gotcha: don't run the rule again for an event you've seen

Day 16's ledger already books a retried request once: same key, same content, same entry. So for the posting I used the event ID as the key and let the ledger handle it.

It didn't get that far. The posting computes the entry first, and the ledger checks the key at insert. For the receipt, computing means reading Goods in transit. On the second delivery, Goods in transit was zero, because the first delivery had moved it. The rule said "nothing in transit yet, wait", and the event never reached the key check.

The fix is order. Look the key up first, inside the lock:

```python
first = tx.execute("SELECT id, event_hash FROM ledger.journal_entry WHERE idempotency_key = :k",
                   {"k": event.key})
if first:
    if first[0]["event_hash"] != event.content_hash():
        raise posting.EventReused(f"event {event.id} was posted as entry #{first[0]['id']} with other content")
    return ledger_repo.Posted(int(first[0]["id"]), True)
return ledger_repo.post(tx, posting.entry_for(event, LedgerFacts(tx)))
```

`event_hash` is the SHA-256 of the type and the detail, stored with the entry. Day 16's request hash couldn't do this job: it's a hash of the entry, and computing the entry is the step that goes wrong. A producer that reuses an event ID for different content (a corrected bill with the same number) gets an exception for the controller, not a silent replay of the old amount.

## Testing it without AWS

The database tests run the Lambda handler against Postgres 16 with the same migrations, one SQS record at a time:

- the eight events post, the trial balance ties to the cent, and 2010 still owes CNY 31,010.00
- the Postgres journal and the pure Python `Journal` produce the same lines for every event
- the receipt delivered again after everything posted is a replay, not a wait
- a receipt before the loading comes back as a batch item failure, then posts
- all eight events in reverse order end at the same balances
- an event with no amount becomes one exception, twice delivered, and no entry
- the same event ID with a different date becomes an exception, "with other content"

The unit tests cover each rule, partial and final bills, and a Hypothesis test: any bill against any estimate clears the accrual to zero. The infra tests check the rule's pattern, the queue and its DLQ, and the Lambda's permissions.

The posting tests run in a few seconds. The whole suite has 565 tests.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
aws events put-events --entries file://tests/fixtures/ledger/put_events_shp_1042.json
awscurl --service execute-api "$API_URL/trial-balance?as_of=2026-12-31"
aws sqs get-queue-attributes --queue-url "$(aws sqs get-queue-url --queue-name truemargin-posting-dlq --query QueueUrl --output text)" --attribute-names ApproximateNumberOfMessages
```

`put-events` sends all eight at once, so some will wait. Give it a few minutes, then check.

What you should see:

| You try | What should happen |
| --- | --- |
| `put-events` with the file | `FailedEntryCount: 0`, eight `EventId`s |
| CloudWatch logs of `truemargin-posting` | Some `waiting:` lines, then eight `-> entry #` lines |
| `GET /trial-balance?as_of=2026-12-31` | `balanced: true`; 1310 `30133.45`, 2000 `10207.18`, 2010 `4331.01`; 1300, 2100 and 2110 `0.00` |
| `GET /trial-balance?as_of=2026-11-30` | 1300 Goods in transit `29958.45`, the goods on the water |
| `put-events` with the file again | Logs say `(replay)` eight times; the trial balance doesn't change |
| An event with `"event_id": "bill:BWF-INV-26-4471"` and amount `4500.00` | No new entry; a row in `ops.exception`: "with other content" |
| A `Freight Billed` event with no `amount` | A row in `ops.exception`, owner `controller`, not retried |
| The DLQ's `ApproximateNumberOfMessages` | `0` |

[Image: trial-balance-dec.png - the GET /trial-balance response for Dec 31]

[Image: posting-logs.png - the posting Lambda's log with waiting, then posted]

[Image: exception-row.png - the ops.exception row for the reused bill number in the query editor]

Cost: an EventBridge rule, two SQS queues and one Lambda, for a few dozen events a month. That's a fraction of a cent: EventBridge custom events are $1.00 per million, SQS is free for the first million requests a month, and the Lambda runs well inside the free tier.

## Close

The ledger doesn't care who posts to it, and now nobody types. A deposit, a B/L, a 7501 and a freight bill each post themselves, in whatever order they arrive, once.

The container's cost is all in inventory: $30,133.45, with every estimate cleared.

Tomorrow: Oakline pays Brightway CNY 31,010.00. It was $4,331.01 when the invoice was booked. What it costs on the day it's paid is a different number, and the difference has to go somewhere.

When a bill comes in over the estimate, where does your team put the difference?
