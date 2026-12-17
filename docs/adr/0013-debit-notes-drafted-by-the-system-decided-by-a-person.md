# 0013: Debit notes drafted by the system, decided by a person, settled as supplier credit

Status: accepted, day 13

## Context

Day 12 left one variance outside tolerance: `PO-1042:2:quantity_short`. Foshan Lianyi invoiced 100 ceramic lamps at 22.00 USD; the warehouse counted 95. 110.00 USD, 5%, an open exception for the AP clerk. The balance was paid weeks ago against the B/L copy, so the money is already with the factory.

Two questions come before any document:

| Question | Evidence | Answer for the lamps |
| --- | --- | --- |
| Was it packed? | The packing list: 19 cartons x 5 pcs, cartons 241-259, quantity column 100 | 95 packed. 5 were billed but never packed |
| Whose risk was it in transit? | The Incoterm: FOB Yantian | Ours from loading, but nothing was lost in transit |

A short the factory never packed is the factory's under any Incoterm. A unit that was packed and did not arrive is a loss in transit: ours under E, F and C terms (a claim on our cargo insurer or the carrier), the seller's under D terms. With no packing list nobody can tell, and claiming from the wrong party costs more than the claim.

How Chinese factories settle a short, in practice:

| Way | What the factory does | Why they like it or not |
| --- | --- | --- |
| Credit on the next PO | Shows the deduction on its next commercial invoice | No money leaves China. An outward T/T needs paperwork at the bank under SAFE rules and a reason code; a smaller invoice does not |
| Refund by T/T | Sends USD back | Bank paperwork, fees on both ends, and a 110.00 USD refund costs a noticeable share of itself |
| Nothing | Argues, or ignores the note | Common when nobody quotes their own packing list back to them |

So the default proposal is credit on the next PO, with refund as the other choice, and a person decides. PLAN.md's decision rights: the system drafts, a person approves anything that changes what we pay a supplier.

## Options

**Who decides, and how the workflow waits**

1. **The match Lambda drafts and marks it approved.** Fast, and nobody ever looks at a claim against a supplier we depend on.
2. **Draft, then a person flips a flag in the database; a scheduled job settles.** Simple, but the waiting, the reminder after a week and the escalation are cron logic spread over rows.
3. **Step Functions Standard with `.waitForTaskToken`.** The workflow drafts, stores its token, and waits up to a week. A person's decision sends the token back. The timeout, the escalation loop and the settle step are visible in the state machine and in its execution history.

**Where the token lives**

4. **`ops.approval_wait`**, a shared table for every approval. Module 5 owns it and builds it on day 24. Creating it now would write into another module's schema.
5. **On the debit note row.** One column, one note, one token. Day 24 can move it.

**How the PDF is made**

6. **reportlab**, as `scripts/make_documents.py` does for the example paperwork. It imports Pillow, a compiled package. Our Lambda bundles carry only our own code (no Docker bundling), so it would not import in the arm64 runtime.
7. **A Lambda layer with reportlab and Pillow built for arm64.** Needs Docker or a matching build host to make; a second artifact to keep in step.
8. **A small PDF writer of our own.** One page, base-14 Helvetica, text, lines and boxes. About 160 lines; the bytes depend only on the input.

**What a credit is**

9. **A negative line on the next PO.** Changes a document the factory already accepted.
10. **A ledger of entries per supplier and currency:** raised by an approved note, applied to a PO, or refunded. The balance is the sum. The PO stays as ordered; what we pay is its total minus credits applied to it.

## Decision

- **Option 3.** State machine `truemargin-debit-note` (Standard, 30-day execution timeout, X-Ray, ERROR logs kept a week). States: draft, then a choice (nothing to claim, already decided, or wait), then **Wait for a person**: `lambda:invoke.waitForTaskToken`, `TimeoutSeconds` 604,800 (7 days). `States.Timeout` goes to **Escalate to the controller**, which moves the exception to `controller` with a new due date, and waits again; after 2 escalations the execution fails with `NoDecision` and the exception stays open. `DebitNoteRejected` (from SendTaskFailure) goes to **Record the rejection**. Approval goes to **Settle the credit**, and the result's event is put on the default bus with source `truemargin`.
- **One execution per variance.** The match Lambdas start it after each match, named `dn-PO-1042-2-quantity_short`. Step Functions refuses a second execution with the same name (`ExecutionAlreadyExists`), so a repeated receipt event drafts nothing twice. Drafting is also idempotent on the variance key.
- **Option 5.** `matching.debit_note.task_token`. A CHECK ties it to status: `pending_decision` if and only if a token is stored. Day 24 can move it to `ops.approval_wait`; this ADR is the note to do so.
- **Separation of duties, three ways.** (a) The workflow's own Lambda (`truemargin-debit-note`) has no `states:SendTaskSuccess`: it cannot resume its own wait. Only `truemargin-debit-note-api` can, and only on this state machine. (b) The API takes the decider from the request's IAM identity (`requestContext.authorizer.iam.userArn`), never from the body. It must look like a person (an IAM user or an assumed-role session), must not be the drafter (`system:debit-note-workflow`), and must not be a session of the workflow Lambda's role (passed in as `SYSTEM_ROLES`). (c) The table refuses `decided_by = drafted_by`, a second decision, and any status that moves backwards (trigger `matching.debit_note_guard`).
- **Decide, record and resume in one transaction.** The API locks the note, records the decision, resolves the exception with a resolution line, then calls SendTaskSuccess or SendTaskFailure. If that call fails (the wait timed out a moment earlier and is escalating), the transaction rolls back and the API answers 409: nothing is recorded that the workflow did not hear.
- **The decisions.** `approve_credit` (settle against the next PO), `approve_refund` (ask for a T/T), `reject` (with a reason of at least 10 characters; the claim is dropped). A note is decided once.
- **Liability first.** `truemargin/matching/liability.py` splits a short into short-packed, lost in transit and unproven, from the invoice, packing list, receipt and Incoterm. Only the short-packed part (plus transit and damage under D terms) is drafted. A short that the factory packed goes to `ops` with the split in the exception's evidence; `insurance.py` has the sums for that claim (110% of CIF, the excess, ICC A/B/C, the carrier's 3-day notice).
- **Option 8.** `truemargin/pdf.py` and `truemargin/matching/debit_note_pdf.py`. The draft says DRAFT FOR APPROVAL and proposes both settlements; the issued note names the one chosen. Stored in a private bucket (S3-managed encryption, TLS only, versioned, kept on stack delete) under `debit-notes/<first 2 of sha256>/<sha256>.pdf`, written with `IfNoneMatch: *` so a retry is a no-op. The API gives a 15-minute presigned link. Numbers are `DN-YYYY-NNNN` from a per-year counter, taken in the drafting transaction, so a failed draft leaves no gap.
- **Option 10.** `matching.supplier_credit` is append-only. A trigger locks the note and refuses: a raise from a note that is not approved or for another amount, a second raise, an application or refund beyond what is left, an application to another supplier's or currency's PO, to the short PO itself, to a received, closed or cancelled PO, or beyond the PO's total. Entry keys (`DN-2026-0001:applied:PO-1044`) make a repeat a refusal, not a double. Views `matching.supplier_credit_balance` and `matching.po_payable`.
- **Exceptions.** `ops.exception` gains three nullable columns, `due_at`, `resolved_at` and `resolution`, with `ADD COLUMN IF NOT EXISTS`. Nothing else in `ops` is touched.

## The running example

| Step | Result |
| --- | --- |
| Match after pass 2 | Starts `dn-PO-1042-2-quantity_short`; puts `Goods Received` for SHP-1042 |
| Draft | DN-2026-0001, 5 x 22.00 = 110.00 USD, PDF stored, status `pending_decision`, exception due in 7 days |
| AP clerk approves credit | Exception resolved: "Debit note DN-2026-0001 approved: 110.00 USD credit against the next FSLY PO (arn:...)" |
| Settle | Credit raised 110.00, applied to PO-1044. PO-1044 total 4,010.00, payable 3,900.00. FSLY balance 0.00 |
| Event | `Supplier Credit Applied`, event id `DN-2026-0001:applied:PO-1044` |

PO-1044 is a small Foshan reorder (60 oak side tables at 48.50, 50 lamps at 22.00) created for this day's tests.

## The ledger contract (module 4)

Day 13 does not edit `truemargin/posting.py`. It sends these events, source `truemargin`, on the default bus:

| Detail-type | When | Detail |
| --- | --- | --- |
| `Goods Received` | Once per shipment, when every PO in it is received and matched with no line waiting for a count | `event_id` `receipt:SHP-1042`, `shipment_ref`, `received_on` (last receipt, 2026-11-25), `short`: `[{po_number, supplier_code, sku, quantity, claim_amount}]` |
| `Supplier Credit Applied` | An approved credit is taken off a PO | `event_id` `DN-…:applied:PO-…`, `note_number`, `supplier_code`, `currency`, `amount`, `shipment_ref`, `from_po_number`, `po_number`, `applied_on` |
| `Supplier Refund Approved` | A refund is approved (no money yet) | `event_id` `DN-…:refund`, the same fields, `approved_on` |
| `Supplier Claim Rejected` | A person rejected the claim | `event_id` `DN-…:rejected`, `po_number`, `amount`, `rejected_on`, `reason` |

`Goods Received` is the one day 17 already posts (Dr Inventory, Dr Supplier claims 1320 110.00, Cr Goods in transit). The `short` list holds only what we claim from suppliers: outside tolerance, short-packed, at the billed price in USD. A short inside tolerance is absorbed into the cost of what arrived. A transit loss under FOB stays with the goods until an insurance claim exists. A test feeds our detail into module 4's `Journal` in place of its fixture and checks the 110.00 on 1320.

Proposed entries for module 4 to add (its rules' EventPattern lists the detail-types it knows, so the three new ones are not routed until then):

| Event | Entry |
| --- | --- |
| Supplier Credit Applied | Dr Accounts payable (PO-1044) 110.00, Cr Supplier claims 1320 110.00. NotReady until PO-1044's payable exists (its Loaded On Board). Its Balance Paid is then 2,697.00, not 2,807.00. Booking it to Supplier deposits instead would trip `_loaded`'s check that deposits equal the PO's deposit terms |
| Supplier Refund Approved | No entry. Cash has not moved. A later `Supplier Refund Received` would post Dr Cash, Cr Supplier claims |
| Supplier Claim Rejected | Dr Inventory 1310 (shipment SHP-1042) 110.00, Cr Supplier claims 1320 110.00: the 95 lamps cost what was paid for 100 |

`matching.event_sent` records each `Goods Received` with a content hash. A shipment whose detail changes after it was sent is logged and not sent again, because the ledger refuses a reused event id with other content; the correcting event is day 19's.

## Consequences

- One more Standard state machine. Cost: 25 USD per million state transitions; a note uses about 8, or 9 more per escalation.
- The PDF writer covers what a debit note needs and nothing more: no images, no fonts beyond Helvetica, printable ASCII only (anything else prints as `?`). A Chinese address in Chinese characters would need a font and a layer; the supplier master has them in English.
- A decision sent in the second between a timeout and the escalation fails with 409 and changes nothing; the person tries again and reaches the new wait.
- A credit with no open PO waits on the balance (`credit_waiting`); day 26's payment run calls `claims_repo.apply_credit`. A refund is closed by `record_refund` when the T/T arrives; that is manual until day 26.
- The match Lambdas gain `states:StartExecution` on this state machine and `events:PutEvents` on the default bus with `events:source` = `truemargin`. The workflow Lambda gains `s3:PutObject` on `debit-notes/*`; the API gains `s3:GetObject` there and the two SendTask actions on this state machine.
- `ops.approval_wait` is not created. Module 5 builds it on day 24 and can move the token there.
- **Not run live.** The workflow ran only through `tests/support/asl.py` with stubbed tasks, the repository against a local Postgres 16, the Lambdas with fake AWS clients. No state machine executed in AWS, no PDF reached S3, and no event reached a bus.
- **To run against the sandbox:** deploy both stacks, then `POST /matches/PO-1042` with `awscurl --service execute-api` after the day 11 receipts are in. Watch `truemargin-debit-note` in the Step Functions console stop at **Wait for a person**. `GET /debit-notes/DN-2026-0001` and open `draftPdfUrl`. Then, as a different IAM user from the one that deployed, `POST /debit-notes/DN-2026-0001/decision` with `{"decision": "approve_credit"}` and watch the execution finish. `GET /suppliers/FSLY/credit` shows the balance. To see the escalation without waiting a week, deploy with `DECISION_WAIT` set to minutes in `truemargin_stack/receiving.py`.
- Nothing was deployed. `cdk synth` and the test suite (837 tests) pass.
