# 0017: Posting rules as data, fed by EventBridge through SQS, posted one at a time and answered from the key first

Status: accepted, day 17

## Context

Day 16 gave TrueMargin a ledger that refuses anything that doesn't balance and books a retried request once. Someone still has to post to it. The business events already exist, or will, in the modules that own them: a deposit is paid (day 4), the container is loaded (day 6), freight and duty are estimated at departure (days 8 to 10), the entry summary is filed (day 9), the goods are received (day 15), the forwarder bills.

Three things make posting harder than "one event, one fixed entry":

- **Some entries depend on the books.** Loading the container moves each PO's deposit to Goods in transit at what the deposit cost (CNY 13,290.00 cost $1,865.26 on Sep 8). The receipt moves whatever is in transit for the shipment, estimates and variances included. The rule has to read the ledger.
- **Events arrive out of order.** A receipt can arrive before the loading it depends on, if the loading was retried. Posting it then would move $0.00 into inventory.
- **Events are delivered more than once.** EventBridge and SQS are at-least-once.

## Options

1. **One Lambda per event type, each writing its own entry in code.** Seven handlers, seven places to get the debit and credit sides right, and no single list an accountant can review.
2. **Rules as data**: one table of event type to journal template (account role, side, amount, which list to repeat over), with one small compute function per rule that does the arithmetic. One posting function fills any template.
3. **Post from each producing module directly** through `ledger_repo.post`. Couples every module to the chart of accounts, and module order matters for build and deploy.

For delivery:

- **EventBridge straight to Lambda (async)**: two retries over a few minutes, then lost or sent to a DLQ. An event that waits for an earlier one needs more patience than that.
- **EventBridge to an SQS FIFO queue**: in order per group, but one stuck message blocks the group (head-of-line), and EventBridge to FIFO needs a message group ID per rule target.
- **EventBridge to a standard SQS queue, Lambda with batch size 1 and partial batch failures.** A message that can't post yet goes back to the queue and is tried again after the visibility timeout.

For concurrency:

- **Reserved concurrency of 1** on the posting Lambda. New accounts have a low concurrency quota and must keep 10 unreserved, so this can fail to deploy.
- **A transaction-scoped Postgres advisory lock** around "read the facts, fill the template, post".

## Decision

Option 2, fed by EventBridge to a standard SQS queue, with an advisory lock.

- **Rules** live in `truemargin/posting.py` as `RULES`: seven `Rule`s (Deposit Paid, Loaded On Board, Costs Accrued, Entry Summary Filed, Goods Received, Freight Billed, Balance Paid). Each names its date field, its description, its lines as `LineTemplate(role, side, amount, currency, each, memo)` and one compute function. Roles map to accounts by currency (`payables` is 2000 for USD and 2010 for CNY). Side `variance` posts a debit or a credit depending on the sign.
- **The EventBridge rule's detail-types are `sorted(RULES)`**, so a new rule is routed by the same change that adds it. Producers put events on the default bus with source `truemargin` and a stable `detail.event_id` (the payment reference, the B/L number, the bill number).
- **Queue**: `truemargin-posting`, visibility timeout 180 s (6 × the Lambda's 30 s), 20 receives, then `truemargin-posting-dlq`. About an hour of patience for an event waiting on an earlier one. SQS-managed encryption, TLS enforced.
- **Lambda**: batch size 1, `ReportBatchItemFailures`. `NotReady` (the earlier event hasn't posted) returns the message as a batch item failure. A permanent error (missing field, unbalanced, a CNY balance payment before day 18, a reused event ID) writes one `ops.exception` row for the controller (`posting:<event id>`, `ON CONFLICT DO NOTHING`) and the message is deleted: retrying won't fix it.
- **What waits for what.** The loading waits until each PO's deposit (from the PO terms, carried on the event) is on the books. The receipt waits for the loading and the departure estimate, so nothing lands in transit after the goods left it. A bill or entry summary waits for the departure estimate it clears. A balance payment waits until the payable exists. A test puts all eight events in reverse order and gets the same trial balance.
- **One at a time**: `pg_advisory_xact_lock(hashtext('ledger.posting'))` in the posting transaction. A receipt and a freight bill for the same shipment can't both read the goods in transit before either posts. Hundreds of events a month make one lock cheap; a per-shipment lock is the next step if it ever isn't.
- **Answered from the key first.** The entry's idempotency key is `event:<event_id>`. Before the rule runs, the posting looks the key up. If it exists with the same `event_hash` (SHA-256 of type and detail), it's a replay and returns the first entry. If the hash differs, the producer reused an ID for other content: `EventReused`, an exception, no retry. The rule must not run again first, because the facts have moved on: after the receipt, nothing is in transit, and the receipt rule would wait forever.
- **Accruals are cleared, not reversed.** A freight bill or entry summary debits the accrual (all of it on the final bill), credits AP for the actual, and puts the difference on the goods: Goods in transit before receipt, Inventory after. Reversing the departure accrual and posting the actual would credit Goods in transit after it is already empty.
- **V008** adds `journal_entry.event_hash` and an index on `(source, source_ref)`, and creates `ops.exception` `IF NOT EXISTS` with the columns agreed with module 5 (days 21 to 25), which owns the exception inbox.

## Consequences

- A posting rule is reviewable as a table, and the test suite checks every rule against a pure Python journal and against Postgres, which must agree to the cent.
- Producers in modules 2 and 3 aren't pushed yet. The events in `tests/fixtures/ledger/shp_1042_events.json` stand in for them, and their freight, duty and CNY figures are illustrative until days 8 to 10 and day 18 produce them.
- A yuan balance payment is refused as `Unsupported` until day 18 adds realized FX. The landed cost variance stays on Inventory until day 19 moves the sold share to 5010.
- An event that waits longer than about an hour lands in the DLQ. Redriving it from the console replays it safely, because of the key.
- One global lock serializes posting. Throughput is far beyond an importer's volume, but the lock is held for the length of one Data API transaction.
- No outside API was added today. Nothing was deployed; `cdk synth` (through the infra tests) and the day 16-17 tests pass (pgvector-only tests from day 4 were not run locally).
