# The Agent Can't Pay Anyone. Here's the Whole Path to Money - Payment Runs, Mercury Approval Requests and Step Functions

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS or against Mercury yet. Sign up for the Mercury sandbox, run `make live-mercury`, replace the fixtures with what it saves, deploy day 26, walk the "What you should see" table and take the screenshots marked Image.]

On Oct 30, Bluewater Freight emails Oakline: "We changed banks. Please pay invoice BWF-INV-26-3390 to the new account below." $4,860.00, due Nov 5.

The AP clerk types the new account into TrueMargin. On Nov 2 the payment run picks up the bill, because it's due within the week. In a lot of back offices, that's where the money goes.

Here it stops. The new account was entered by one person and verified by nobody, and Mercury has no recipient for it. The bill sits in the run as held, with two reasons, and nothing about it reaches the bank until the controller calls Bluewater on the number already on file.

This is day 26 of TrueMargin, a 30-day build of an importer's back office on AWS. Days 21 to 25 give agents a lot to do. Today is about the one thing none of them can do: pay anyone.

## Prepare, approve, release: three people

Moving money has three steps, and each belongs to a different person:

| Step | Who | Where |
| --- | --- | --- |
| Prepare the run | AP clerk | TrueMargin builds it from PO terms and bill due dates |
| Approve the run | AP lead, not the preparer | TrueMargin, which then asks the bank |
| Release the money | Controller | Mercury's web app, or the bank's wire screen for factories |

TrueMargin never releases anything. For ACH it creates a Mercury **send-money approval request**: a payment that waits in Mercury until an admin approves it there. Mercury requires that admin to be a different user from the one whose token created the request. For a factory wire, TrueMargin prepares the instruction and the controller keys it at the bank.

A few terms:

- **T/T** (telegraphic transfer) is a plain wire. Oakline pays its factories 30% at order and 70% against the copy of the B/L. Cheap and fast, and once it's gone, it's gone.
- **A letter of credit** puts a bank between buyer and seller: the seller is paid when its documents match the credit. Safer for both sides, slower, and it costs fees. Oakline doesn't use one for $14,000 orders, so it's out of scope.
- **Positive pay** is a bank service that checks each payment against a list the payer sent. Mercury's approval request plays a similar role here: the bank holds what TrueMargin asked for until a person says yes.
- **Recovery** is a second transaction. An ACH can be reversed within five banking days, and only for an error such as a wrong amount or a duplicate. A wire recall needs the receiving bank and the beneficiary to agree. Otherwise you ask for a refund or a credit, and book both as new entries.

## The running example: two runs

Run PR-2026-09-04 pays the two deposits: $4,152.00 to Foshan Lianyi for PO-1042 and CNY 13,290.00 to Dongguan Brightway for PO-1043, both as prepared wire instructions.

Run PR-2026-11-02 has everything planted in it:

| Item | Amount | Result |
| --- | ---: | --- |
| Keystone KCB-26-4471 | $510.00 | Ready: ACH approval request |
| Keystone "KCB 26 4471" | $510.00 | Skipped: the same bill typed again |
| Keystone KCB-26-4520 | $395.00 | Skipped: due Dec 4 |
| Bluewater BWF-INV-26-3390 | $4,860.00 | Held: bank details unverified, no Mercury recipient |
| PO-1042 balance | $9,688.00 | Held: B/L copy in, but 100 lamps invoiced and 95 packed (day 3). Suggested short pay $9,578.00 |
| PO-1043 balance | CNY 31,010.00 | Held: no B/L copy yet, though the AP lead asked to include it |
| Both deposits | | Skipped: already in run PR-2026-09-04 |

One payment goes to the bank: $510.00. When the controller calls Bluewater and learns the email was fake, they reject the new account. Bluewater's old, verified account comes back, and the run pays $5,370.00 in all.

## What I built

![TrueMargin day 26](../diagrams/day26-supplier-payments-prepare-never-pay.png)

- **`truemargin/payments/`**: the run builder (pure Python), the controls (who may do what, which status can follow which), the wire instruction, and the events for the ledger.
- **`integrations/mercury/client.py`**: a client for approval requests, requests and recipients, and nothing that moves money.
- **Migration V015**: `ops.payee`, `ops.payee_account` (versioned bank details), `ops.payment_run`, `ops.payment_request` and `ops.payment_event`, written only by a `tm_payments` login.
- **`TrueMarginPayments` stack**: its own HTTP API with 8 routes, a Payment API Lambda, a Payment bank Lambda, the `truemargin-payments` state machine and two secrets.
- **`policies/payments.cedar`**: what agents may do on this path. Nothing.

## How it works (follow the numbers)

1. The AP clerk posts a run date. TrueMargin finds what's due within 7 days, skips what's already paid or in a run, and holds what isn't safe to pay.
2. The AP lead approves. The database refuses if the AP lead prepared it.
3. The run, its holds and every step are stored.
4. Approving starts the workflow, with an execution named after the run.
5. The bank Lambda submits the ready items.
6. Each ACH item becomes one approval request in Mercury, with an idempotency key. Each wire becomes an instruction.
7. The controller releases the ACH in Mercury and keys the wires at the bank.
8. Every hour the workflow checks Mercury, records what happened and compares it with what was approved. After three days with nothing released, it marks the run stale for the controller.
9. Each released payment goes to the ledger on EventBridge.

## The key code

### The database knows who may approve

The rule that matters most is one line of SQL:

```sql
CONSTRAINT payment_run_preparer_cannot_approve CHECK (approved_by IS NULL OR approved_by <> prepared_by),
```

The API checks it first and returns a readable 403. The constraint is there for the day someone writes a second API.

The payment tables have one writer, a `tm_payments` login with its own secret. A trigger checks `current_user`, so the master login used by the other days can read a run but not change one. Amount, payee, bank account and holds never change after a request is stored. To change one, cancel it and prepare again.

### One payment per thing owed

A run can be built twice, or two runs can overlap. A partial unique index refuses a second live payment for the same deposit, balance or bill, across every run:

```sql
CREATE UNIQUE INDEX IF NOT EXISTS payment_request_one_live_per_source
    ON ops.payment_request (source_ref) WHERE status NOT IN ('held', 'cancelled', 'rejected', 'blocked');
```

A bill is keyed by payee and its number with spaces and dashes removed, so "KCB-26-4471" and "KCB 26 4471" are the same bill.

### Asking the bank once

Every request carries an idempotency key, `truemargin:PR-2026-11-02:BILL/KEYSTONE/KCB264471`, and the same key in its note. A timeout doesn't mean the request failed. It means you don't know:

```python
try:
    return self.request_send_money(account_id, **kwargs), "created"
except MercuryTimeout:
    sleep(2.0)
    found = self.find_request(account_id, kwargs["idempotency_key"])
    if found:
        return found, "found_after_timeout"
    return self.request_send_money(account_id, **kwargs), "retried"
```

The same idea one level up: approving starts an execution named `PR-2026-11-02-submit`. Step Functions refuses a second execution with the same name, so a double click on Approve submits once.

### No agent, proven three ways

The Cedar policy forbids every agent every payment and bank-detail action. In Cedar, one matching forbid beats any permit, including a permit some later file adds:

```cedar
@id("payments-no-agent")
forbid (
    principal is TrueMargin::Agent,
    action in TrueMargin::Action::"PaymentActions",
    resource
);
```

Cedar is only as good as the code that calls it, so the IAM test reads the synthesized CloudFormation of every stack. Only the bank Lambda's role can read the Mercury token. Only the three payment functions can read the `tm_payments` login. Any role whose name looks like an agent or a runtime must have none of those rights. To prove the test isn't vacuous, a second test plants four agent roles (one with `secretsmanager:*` on `*`, one with `AdministratorAccess`) and checks that it finds all four.

The third proof is the constraint above. Even a person can't approve their own run.

## The gotcha: a float is valid JSON

Mercury's API documents `amount` as a number, a double. $4,152.00 as a float is fine. $0.10 + $0.20 as floats is 0.30000000000000004. I wanted the client to send amounts as exact decimal text and to refuse floats outright.

My first version left the refusal to `json.dumps`: it would call my check for anything it didn't know how to write. The test that sends a float got a request body back instead of an error.

`json` knows how to write a float, so my check never ran. The fix walks the payload first:

```python
def walk(o: Any) -> Any:
    if isinstance(o, float):
        raise TypeError("no floats in a payment request")
    if isinstance(o, Decimal):
        key = f"__dec{len(marks)}__"
        marks[key] = format(o, "f")
        return key
```

Each Decimal becomes a placeholder, and the placeholders are swapped back as bare numbers after `json.dumps`, so the body says `"amount":9688.00`. Responses are parsed with `parse_float=Decimal`, and the client refuses to turn a float from a response into money.

## Testing it without AWS or Mercury

The Mercury fixtures in `tests/fixtures/mercury/` are written from Mercury's public API reference. They were not captured from a live account. `make live-mercury` runs the same calls against the sandbox and saves the real responses to replace them. Three things to confirm there: what a replayed idempotency key returns, whether the note comes back in the request's memo (the timeout lookup depends on it), and whether approval requests can carry international wires.

The database tests run the Lambda handlers against Postgres 16 with every migration, as the `tm_payments` role:

- the Nov 2 run holds, skips and pays exactly the table above
- the same run submitted twice creates one bank request
- a timeout on submit is looked up, not sent again
- cancel before submit sends nothing; cancel after submit asks the controller to reject in Mercury; cancel after release returns the recovery steps
- the preparer can't approve, the person who entered bank details can't verify them, and the master login can't write a payment row
- a Mercury recipient edited in the bank after the call-back blocks the payment
- a yuan wire isn't released without the dollars the bank debited
- a released deposit posts through Day 17's own posting rules

The infra tests walk the state machine: submit, check, wait, release, announce; nothing to send; three days with no release; a failed submit. Day 26 adds 199 tests. The whole suite has 1,075.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
aws secretsmanager put-secret-value --secret-id truemargin/mercury --secret-string '{"token":"<sandbox token>","accountId":"<sandbox account id>"}'
awscurl --service execute-api -X POST "$PAYMENTS_API_URL/payment-runs" -d @run-2026-11-02.json
awscurl --service execute-api -X POST "$PAYMENTS_API_URL/payment-runs/PR-2026-11-02/approve"
awscurl --service execute-api "$PAYMENTS_API_URL/payment-runs/PR-2026-11-02"
```

`run-2026-11-02.json` is `runs.balances` from `tests/fixtures/payments/running_example.json`, with its `bills` and `evidence`. The payees and accounts come first, through `POST /payees/{payeeCode}/accounts`. Approve as a different IAM user from the one who prepared.

What you should see:

| You try | What should happen |
| --- | --- |
| `POST /payment-runs` for Nov 2 | 201; one ready item ($510.00), three held, four skipped |
| Approve as the same user who prepared | 403, "the person who prepared this run cannot approve it" |
| Approve as the AP lead | 200, `submit: PR-2026-11-02-submit` |
| Approve again | 409, "not prepared"; still one execution |
| Mercury sandbox, Approvals | One request for $510.00 to Keystone, waiting |
| Approve it in Mercury as the controller | Within the hour the request is `released`, the run is `closed` |
| EventBridge, default bus | One `Supplier Bill Paid` from `truemargin.payments` |
| `POST /payment-runs/PR-2026-11-02/cancel` before releasing | `reject_in_bank` lists the Keystone bill |

[Image: run-held.png - the GET of run PR-2026-11-02 with its holds]

[Image: mercury-approval.png - the approval request waiting in the Mercury sandbox]

[Image: workflow-done.png - the truemargin-payments execution graph after release]

Cost: two Lambdas, a state machine that wakes once an hour for a few days per run, and two secrets at $0.40 a month each. Under a dollar a month, almost all of it the secrets. The Mercury sandbox is free.

## Close

Every agent in TrueMargin can read a run. None of them can prepare one, approve one or see a bank account, and a test fails the build if one ever could. The money moves when three people have each done their part, and the last of them does it in the bank.

Tomorrow: the cases that decide whether an agent change ships, written by the people who handle the exceptions.

Who on your team can change a supplier's bank details, and who checks it?
