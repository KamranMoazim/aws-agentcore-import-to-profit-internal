# 0026: Supplier payments are prepared in TrueMargin and released by a person in the bank; no agent is on the path

Status: accepted, day 26

## Context

Oakline pays four kinds of supplier in the running example: Foshan Lianyi (FSLY, USD) and Dongguan Brightway (DGBW, CNY) by T/T wire on 30/70 terms, and Bluewater Freight and Keystone Customs Brokers by ACH against their bills. The money leaves from a Mercury account.

Day 26 has to turn "what is owed" into payments without letting anything automated move money:

- A **payment run** picks what is due from PO terms and bill due dates. The 30% deposit is due at order. The 70% balance is due against the copy of the B/L, so it has no date until the copy is in.
- **Dual control**: one person prepares, a second approves in TrueMargin, and a third releases in the bank.
- **Bank detail changes** are the classic fraud ("we changed banks"). A new account version is held until someone other than the person who entered it has verified it by a call-back.
- **Idempotency**: a retried request, a timed-out POST or a double click must not pay twice.
- **Recovery**: once money moves, there is no undo, only a second transaction (ACH reversal, wire recall, refund or credit).

The planted problems in the running example:

| Item | Problem | What the run does |
| --- | --- | --- |
| PO-1042 balance, $9,688.00 | B/L copy in, but day 3 found 100 lamps invoiced and 95 packed | Held: `open_document_discrepancy`, suggested short pay $9,578.00 |
| PO-1043 balance, CNY 31,010.00 | No B/L copy yet; the AP lead includes it anyway | Held: `awaiting_bl_copy` |
| Bluewater BWF-INV-26-3390, $4,860.00 | New bank details from an email three days before the run, unverified, no recipient in Mercury | Held: `bank_details_unverified`, `no_bank_recipient` |
| Keystone KCB-26-4471, $510.00, entered twice as "KCB 26 4471" | Duplicate bill | The second one is skipped: `duplicate_bill` |
| Keystone KCB-26-4520 | Not due within 7 days | Skipped: `not_due` |
| Both deposits | Already paid in run PR-2026-09-04 | Skipped: `already_in_a_run` |

The Nov 2 run sends one payment to the bank: Keystone $510.00 by ACH. After the controller rejects Bluewater's new account, the run pays Bluewater's verified account too ($5,370.00 in all).

## Options

1. **An agent prepares and pays** through a payments tool. Rejected outright. PLAN.md and Kamran's decision: agents never pay.
2. **TrueMargin pays through Mercury's send-money API** (`POST /account/{id}/transactions`). Money leaves on TrueMargin's word; the bank's own dual control is bypassed.
3. **TrueMargin creates a send-money approval request** (`POST /account/{id}/request-send-money`), which waits in Mercury until an admin, a different user from the token's creator, approves it in Mercury's web app. TrueMargin never holds a token that can release money.

## Decision

- **Option 3 for ACH.** `integrations/mercury/client.py` creates approval requests only. It refuses wires, refuses floats, and sends the amount as exact decimal text. The token is scoped to RequestSendMoney.
- **Factory wires are prepared instructions**, not API calls (`truemargin/payments/instructions.py`): SWIFT, account ending, amount and currency, charges OUR, purpose, remittance text in SWIFT field 70's 4 lines of 35. The controller keys the wire at the bank and records the bank's reference (`POST /payment-requests/{id}/wire-sent`). For a yuan wire the controller also gives the USD the bank debited, because the ledger books cash at what left the account.
- **The run is pure Python** (`truemargin/payments/runs.py`): payables in, a run out with ready, held and skipped items and the reason for each. The database stores it as built.
- **Tables in schema `ops`** (migration V015): `payee`, `payee_account` (versioned; `verified_by <> entered_by`), `payment_run`, `payment_request`, `payment_event` (append-only, the outbox for the ledger). The constraints that matter most:
  - `payment_run_preparer_cannot_approve` (`approved_by <> prepared_by`),
  - `payment_request_held_is_not_paid` (a request with holds can only be held or cancelled),
  - the partial unique index `payment_request_one_live_per_source` (one live payment per thing owed, across every run),
  - triggers that freeze amount, payee, account and holds, and allow only listed status moves.
- **A separate login role, `tm_payments`**, is the only writer of the payment tables. A trigger checks `current_user`, so the master login used by other days can read but not write them. A custom resource sets its password from its own secret.
- **A separate stack, `TrueMarginPayments`**, with its own HTTP API (8 routes, IAM auth), three Lambdas and a state machine:
  - **Payment API Lambda**: builds runs, approves, cancels, records wires. Holds the payments DB login and `states:StartExecution`, nothing on the bank.
  - **Payment bank Lambda**: the only reader of the Mercury token. It submits and checks; it cannot start a run.
  - **`truemargin-payments` state machine**: submit, check hourly, announce releases, mark stale after 72 checks (3 days).
- **Approving starts an execution named `{runRef}-submit`.** Step Functions refuses a second execution with that name, so a double approve can't submit twice.
- **Every request carries `idempotencyKey = truemargin:{run}:{item}`** and the marker `[tm:{key}]` in its note. After a timeout the client looks the request up by marker before it posts again (`submit_once`: created, found_after_timeout or retried).
- **Cancel**: before submit, TrueMargin cancels. After submit, Mercury's documented cancel endpoint covers only recipients and reimbursements, so cancel is modeled as the controller rejecting the request in Mercury; TrueMargin records `cancel_requested` and sees the rejection on its next check. After release it is too late, and the API returns the recovery steps.
- **Reconcile** what the bank shows against what was approved (amount, recipient, method), and check the Mercury recipient's account and routing endings against the verified account before submitting. A recipient edited in the bank after the call-back blocks the payment.
- **Released payments go to the ledger** as EventBridge events. PO instalments use Day 17's contract (source `truemargin`, `Deposit Paid` or `Balance Paid`, `detail.event_id` = the idempotency key). Paid bills go out as `Supplier Bill Paid` under source `truemargin` with the vendor's ledger `supplier_code` (its supplier record, else the QuickBooks vendor map, so Bluewater is `BWF`); day 17 posts it (Dr Accounts payable, Cr Cash) since 18 Dec 2026, see ADR 0031.
- **No agent on the path, proven three ways:**
  - `policies/payments.cedar` forbids every `TrueMargin::Agent` every payment and bank-detail action, with a schema, tested with cedarpy. Day 23 can include it as is.
  - An IAM test over the synthesized templates of every stack: only the bank Lambda's role reads the Mercury token; only the three payment functions read the payments DB login; only the API role can start the workflow; no role whose name looks like an agent or runtime has any of those rights. A planted agent role proves the check finds them.
  - The database refuses an approver who is the preparer, and a verifier who entered the bank details.

## Consequences

- **Fixtures were not captured live.** `tests/fixtures/mercury/` is written from Mercury's public API reference (its README lists the assumptions). `make live-mercury` (`scripts/live_mercury.py`) runs the same calls against the sandbox with `MERCURY_TOKEN`, `MERCURY_ACCOUNT_ID` and `MERCURY_RECIPIENT_ID`, and saves the responses to replace them. To confirm on the first sandbox run:
  - whether a replayed `idempotencyKey` returns the first request or an error,
  - whether the request's `note` comes back in `memo` (the timeout lookup depends on it),
  - international wire support through approval requests.
- **Stubs for days not built:** bills and B/L-copy evidence are passed in by the caller until the days that store them (8 and 9) are built. A yuan wire's event carries `usd_paid`, the dollars the controller says the bank debited, which is what Day 18's Balance Paid rule needs to book realized FX.
- **paid_on is the UTC date of release.** There is no company time zone setting yet; a payment released in the US evening books on the next day.
- **Deviations from PLAN.md:**
  - Bank details live in `ops.payee_account`, not `master.supplier_bank_account`, because forwarders and brokers are payees but not suppliers, and the payments role should own the table it guards.
  - A separate stack and HTTP API instead of routes on Day 1's API, so the payment path has its own IAM boundary.
  - One bank Lambda with three actions instead of one per step, so only one role reads the token.
  - No `ops.approval` table: the approval is the run's `approved_by`, checked by the database. Module 5's tables (`exception`, `exception_event`, `approval_wait`, `decision_record`) are not created here.
- The setter Lambda for the `tm_payments` password reads the master secret. It is the one exception to "only payment functions touch payment secrets", and it runs only on deploy.
- Nothing was deployed. `cdk synth` and the full suite (1,075 tests, 199 of them day 26) pass.
