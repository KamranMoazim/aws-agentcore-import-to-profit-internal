# 95 Arrived, 100 Were Invoiced - a Debit Note Workflow on Step Functions, Task Tokens and a Supplier Credit Ledger

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. The workflow ran only through the ASL test runner with stubbed tasks, the database code on a local Postgres 16, and the Lambdas with fake AWS clients. Deploy day 13 on top of day 12, receive both POs, approve the debit note as a second IAM user, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Yesterday the match found it. Foshan Lianyi billed 100 sage ceramic lamps at 22.00 USD. The warehouse in Newark counted 95.

110.00 USD. The balance went out weeks ago against the bill of lading copy, so there is nothing left to hold back. The money is in China.

Before anyone writes to the factory, one question: whose loss is it? If the lamps fell off a forklift in Yantian, writing to Foshan is the wrong letter.

This is day 13 of TrueMargin, a 30-day build of an importer's back office on AWS. Today the system drafts the claim, waits for a person, and turns the answer into a credit on the next order.

## Never packed, or lost on the way?

Three documents answer it. The invoice says what was billed. The packing list says what went into the cartons. The receipt says what came out of them.

Foshan's packing list LY-PL-260918 has the lamps in cartons 241 to 259. That is 19 cartons of 5 pieces each: 95 lamps. Its quantity column says 100, and so does the invoice. Our warehouse counted 95, exactly what the cartons hold.

So the 5 lamps were never packed. That is the factory's mistake under any Incoterm.

Change one fact and the answer flips. If the packing list had said 20 cartons x 5 = 100, the factory packed them and we lost 5 after loading.

| Packed | Received | Missing | What it is | Whose loss under FOB |
| --- | --- | --- | --- | --- |
| 95 | 95 | 5 | Billed, never packed | The factory's. Debit note |
| 100 | 95 | 5 | Packed, lost in transit | Ours. Cargo insurer or carrier |
| no packing list | 95 | 5 | Unknown | Nobody yet. Ask for the packing list first |

Under FOB the risk passed to us when the goods were loaded on board in Yantian. A loss at sea or on the dock is ours to claim from our insurer or the carrier, not from the factory. Under DAP or DDP the seller carries the risk to our door, and both rows would be the seller's.

## Cargo insurance, the short version

When the loss is ours, the claim goes to the insurer. Four things decide what comes back:

| Term | What it means |
| --- | --- |
| ICC (A) | All risks, minus the exclusions. Theft and rough handling are in |
| ICC (B) and (C) | Named perils only. (C) covers fire, sinking, collision. Not theft |
| 110% of CIF | The usual insured value: cost, insurance, freight, plus 10% |
| Excess | The part of each claim you pay yourself |

Two dates matter for a carrier claim under US law (COGSA). Written notice within 3 days of delivery for loss you couldn't see at the door. Suit within 1 year.

And one thing no insurer pays for: goods that were never packed. Short-packing isn't a transit loss.

The excess often decides it. Say 5 lamps of 100 were lost in transit, the lamps' CIF value is 2,400.00 USD, and the excess is 250.00 USD. Insured value 2,640.00. The 5 lamps' share is 132.00. The insurer pays nothing. That's a test in `insurance.py`.

## Debit note, credit or refund

A debit note is our document. It says: you billed us for 5 lamps you didn't ship, and we are taking 110.00 USD off your account.

The factory can settle it two ways:

| Way | What happens | How factories feel about it |
| --- | --- | --- |
| Credit on the next PO | Their next invoice shows the deduction | Preferred. No money leaves China |
| Refund by T/T | They wire 110.00 USD back | Disliked. Outward payments need paperwork at the bank under China's foreign exchange rules, and fees eat a noticeable share of 110.00 |

So the draft proposes both, credit first. A person picks. Until it's settled, the credit sits on a supplier balance: raised by the approved note, used when applied to a PO or refunded.

## What I built

![TrueMargin day 13](../diagrams/day13-debit-notes-and-supplier-credit.png)

```
Match Lambda (day 12)        after a match: one StartExecution per short outside tolerance
                             and "Goods Received" once per shipment, on the default bus
Step Functions Standard      truemargin-debit-note
  Draft debit note           Lambda: who bears it, DN-2026-0001, PDF to S3, row in Aurora
  Wait for a person          .waitForTaskToken, 7 days; timeout -> escalate to the controller
  Settle the credit          credit raised, applied to PO-1044, issued PDF
  Announce the settlement    PutEvents "Supplier Credit Applied"
AP clerk -> POST /debit-notes/{noteNumber}/decision   IAM auth; SendTaskSuccess or SendTaskFailure
         -> GET  /debit-notes/{noteNumber}            status and a 15-minute link to the PDF
         -> GET  /suppliers/{supplierCode}/credit     the balance per currency
```

New code:

- `truemargin/matching/liability.py`: splits a short into never packed, lost in transit, and unproven.
- `truemargin/matching/insurance.py`: ICC A/B/C, 110% of CIF, the excess, the carrier's dates.
- `truemargin/matching/debit_note.py`: statuses, numbers, who may decide, the reason paragraph.
- `truemargin/pdf.py` and `truemargin/matching/debit_note_pdf.py`: a one-page PDF, the same bytes every time.
- `truemargin/matching/credit.py`: the credit ledger as pure code, for Hypothesis.
- `db/claims_repo.py` and `db/migrations/V019__debit_notes.sql`: `matching.debit_note`, `matching.supplier_credit`, the guards, and three columns on `ops.exception`.
- `lambdas/debit_note`, `lambdas/debit_note_api`, and the state machine in `truemargin_stack/receiving.py`.

## How it works (follow the numbers)

1. The day 12 match finds the lamps short outside tolerance and starts an execution named `dn-PO-1042-2-quantity_short`. A second start with that name is refused.
2. The state machine calls the debit note Lambda to draft, then waits with a task token.
3. The draft PDF goes to S3, keyed by its own SHA-256.
4. The note, the token and a 7-day due date on the exception go into Aurora. Status `pending_decision`.
5. The AP clerk reads the note and sends a decision with SigV4.
6. API Gateway checks IAM and invokes the debit note API Lambda.
7. In one transaction it records the decision, under the caller's IAM ARN, and resolves the exception.
8. In the same transaction it sends the token back with SendTaskSuccess.
9. The workflow settles: 110.00 USD raised, applied to PO-1044, and a `Supplier Credit Applied` event for the ledger.

## The key code

### Whose loss, in two lines

```python
    short_packed = max(0, invoiced - max(packed, received))
    lost = max(0, min(packed, invoiced) - received)
    return Split(invoiced, packed, received, damaged, incoterm, short_packed, lost, 0, ours)
```

Never packed is what was billed beyond what was packed, or received if the warehouse found more than the packing list. Lost is what was packed (up to what was billed) but not counted in. For the lamps: `100 - 95 = 5` and `95 - 95 = 0`. A Hypothesis test checks that the two always add up to what's missing.

Only the never-packed part is drafted under FOB. A short that turns out to be a transit loss gets no debit note. Its exception moves to `ops`, with the split in the evidence.

### The workflow waits a week, then asks someone else

```python
        wait = tasks.LambdaInvoke(
            self, "Wait for a person", lambda_function=self.note_fn,
            integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
            payload=sfn.TaskInput.from_object({"action": "await", "noteNumber": note_no,
                                               "token": sfn.JsonPath.task_token}),
            task_timeout=sfn.Timeout.duration(DECISION_WAIT), result_path="$.decision")
```

The Lambda stores the token on the note's own row and returns. The execution stays paused, for free, until someone sends the token back or 7 days pass. A timeout moves the exception to the controller and waits again. After 2 escalations the execution fails with `NoDecision` and the exception stays open.

The token lives on `matching.debit_note.task_token`, not in a shared approvals table. That table belongs to another module and arrives on day 24. The ADR says to move it then.

### The system drafts, a person decides

```python
    decider = (decider or "").strip()
    m = PERSON_ARN.match(decider)
    if not m:
        raise NotAllowed(f"{decider or 'an unknown caller'} is not a person's IAM identity")
    if decider == drafted_by:
        raise NotAllowed("the identity that drafted a debit note cannot decide it")
    role = m.group(2)
    if role and role in system_roles:
        raise NotAllowed(f"{role} is the system's own role: the system drafts, a person decides")
```

The decider comes from the request's IAM identity, never from the body. A body that says `"decidedBy": "someone-else"` is ignored; a test sends one. Three more walls behind this:

- The workflow's own Lambda has no `states:SendTaskSuccess`. It can't resume its own wait.
- Only the API Lambda can, and only on this state machine. An infra test checks every role.
- The table refuses `decided_by = drafted_by`, a second decision, and a status that moves backwards.

### Decide and resume, all or nothing

```python
        out = {"noteNumber": r["note_number"], "decision": d.value,
               "settlement": settlement.value if settlement else None, "decidedBy": decider}
        resume(r["task_token"], d, out)
        return {**out, "status": status, "resolution": text}
```

`resume` calls SendTaskSuccess, or SendTaskFailure for a rejection, inside the database transaction. If the wait timed out a second earlier, Step Functions answers `TaskTimedOut`, the transaction rolls back, and the API returns 409. Nothing is recorded that the workflow didn't hear.

### A credit can't be spent twice

```sql
    IF v_used + NEW.amount_minor > v_raised THEN
        RAISE EXCEPTION 'credit entry %: % would take more than the % left on note %', NEW.entry_key,
            NEW.amount_minor, v_raised - v_used, n.note_number USING ERRCODE = 'check_violation';
    END IF;
```

`matching.supplier_credit` only takes inserts. The trigger locks the note first, so two applications run one after the other. It also refuses a credit on another supplier's PO, on another currency, on the short PO itself, or on a PO that's received, closed or cancelled. Each entry has a key, `DN-2026-0001:applied:PO-1044`, so the same application twice is refused, not doubled.

PO-1044 is a small Foshan reorder made for today's tests: 60 oak side tables at 48.50 and 50 lamps at 22.00. Total 4,010.00 USD. After the credit, `matching.po_payable` says 3,900.00.

## The gotcha: ON CONFLICT DO NOTHING still runs the trigger

Settling has to be safe to run twice. Step Functions retries a Lambda that timed out, and the second run may find the work done. So every insert was `ON CONFLICT (entry_key) DO NOTHING`. The second run should change nothing.

The test for it failed with an error I didn't expect:

```
credit entry DN-2026-0001:applied:PO-1044: 11000 would take more than the 0 left on note DN-2026-0001
```

A `BEFORE INSERT` trigger runs before Postgres checks the unique index. The trigger saw a second 110.00 application, counted the first, found nothing left, and raised. The `ON CONFLICT` clause never got its turn.

The trigger was right. A second application of the same credit is exactly what it's there to stop. So the code now looks for the entry key first and answers plainly ("already applied to PO-1044"). The trigger stays as the last wall for anyone who skips that check.

## The PDF without reportlab

The example paperwork in this repo is made with reportlab. I planned to use it for the debit note too. It imports Pillow, a compiled package. Our Lambda bundles carry only our own code, with no Docker build, so it wouldn't import on arm64.

A debit note is one page of Helvetica, lines and boxes. `truemargin/pdf.py` writes that in about 160 lines. No clock goes into the file, and the document ID is a hash of the content, so the same note gives the same bytes. The S3 key is that hash. A retry writes the same key with `IfNoneMatch: *` and changes nothing.

![The draft debit note](../examples/shipment-1042/dn-2026-0001-draft.png)

The reason paragraph quotes the factory's own documents back: "Your packing list LY-PL-260918 packs item LY-LP-2210 in cartons 241-259: 19 cartons x 5 pcs = 95 pcs." A factory argues with your count. It's harder to argue with its own packing list.

## Telling the ledger

Day 17's posting rules already know `Goods Received`: Dr Inventory, Dr Supplier claims, Cr Goods in transit. Now something sends it. Once every PO on SHP-1042 is received and matched, the match Lambda puts one event:

```json
{"event_id": "receipt:SHP-1042", "shipment_ref": "SHP-1042", "received_on": "2026-11-25",
 "short": [{"po_number": "PO-1042", "supplier_code": "FSLY", "sku": "LAMP-CER-SAGE",
            "quantity": 5, "claim_amount": "110.00"}]}
```

A test runs it through day 17's journal and finds 110.00 debited to 1320, Supplier claims.

Three new events go out too: `Supplier Credit Applied`, `Supplier Refund Approved` and `Supplier Claim Rejected`. The ledger module doesn't post them yet. ADR 0013 proposes the entries. The credit clears 1320 against PO-1044's payable. A rejection moves the 110.00 into the cost of the 95 lamps.

## Testing it without AWS

837 tests now, 84 new:

- Pure code (25 unit tests): the liability split for FOB and DDP, with Hypothesis on the sum. Insured value rounded up. The 250.00 excess that swallows a 132.00 claim. Numbers, words ("SAY US DOLLARS ONE HUNDRED AND TEN ONLY"), who may decide. The PDF is the same bytes twice and reads back. The credit ledger under Hypothesis: the balance never goes negative, and what's used plus what's left always equals what was raised.
- On a real Postgres (38 tests): the lamps draft DN-2026-0001 for 110.00 USD. A packing list of 20 cartons drafts nothing and sends the exception to ops. Waiting sets a due date; a week of silence moves it to the controller. Approval resolves the exception. The drafter, the workflow's role and a non-person ARN are refused. A failed resume records nothing. Credit lands on PO-1044, settling twice changes nothing, a second application is refused, and the ledger can't be edited or deleted. Refund and reject paths. The Lambdas with fake Step Functions, EventBridge and S3. The same Hypothesis property on the real tables.
- Infra and ASL (21 tests): walks for approve credit, approve refund, reject, a timeout then approval, two timeouts, and nothing to claim. Only the API can send the token back. The bucket is private, encrypted, versioned and TLS only.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
awscurl --service execute-api -X POST "$API_URL/matches/PO-1042"
awscurl --service execute-api "$API_URL/debit-notes/DN-2026-0001"
awscurl --service execute-api -X POST "$API_URL/debit-notes/DN-2026-0001/decision" \
  -d '{"decision": "approve_credit"}'
awscurl --service execute-api "$API_URL/suppliers/FSLY/credit"
```

Days 11 and 12 come first: both POs received in the Cin7 Core trial and matched. Make the decision as an IAM user or a role session that a person uses. For PO-1044, create the reorder from `tests/fixtures/example/po_1044.json` with `POST /purchase-orders`.

What you should see:

| You try | What should happen |
| --- | --- |
| Match PO-1042 after receiving | An execution `dn-PO-1042-2-quantity_short` paused at "Wait for a person". One `Goods Received` event for SHP-1042 |
| `GET /debit-notes/DN-2026-0001` | Status `pending_decision`, 110.00 USD, a `draftPdfUrl` that opens the draft |
| Match PO-1042 again | No second execution, no second event |
| Decide with a session of the debit note Lambda's role | 403: the system drafts, a person decides |
| `{"decision": "reject", "reason": "no"}` | 400: a rejection needs a reason |
| `{"decision": "approve_credit"}` as an AP clerk | 200. The execution goes to "Settled". The exception is resolved with your ARN in the resolution |
| The same decision again | 403: already decided |
| `GET /suppliers/FSLY/credit` | Raised 110.00, applied 110.00, balance 0.00 |

[Image: execution-waiting.png - the Step Functions graph paused at Wait for a person]

[Image: debit-note-pdf.png - DN-2026-0001 opened from the presigned link]

[Image: execution-settled.png - the same execution after approval, ending at Settled]

Cost: Step Functions Standard is 25 USD per million state transitions. A note uses about 8. The wait itself costs nothing. Two more Lambdas and a bucket of one-page PDFs.

## Close

The match said 5 lamps were missing. Today the system worked out whose they were, wrote the letter, and waited for a person to sign off. The 110.00 USD comes back as a smaller invoice on PO-1044.

Tomorrow the lamps that did arrive get a cost. What did one lamp cost when two shipments came in at different prices? Weighted average cost, worked out in Postgres in the same transaction as the stock movement.

Do your suppliers settle shorts with a credit or a refund?
