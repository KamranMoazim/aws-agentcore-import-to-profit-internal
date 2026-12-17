# The Agent Writes the Email. A Person Presses Send. - Supplier Letters, SES and a Bank-Change Screen on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 25, verify the From address in SES, approve the lamps' debit note, ask for the letter, check the "What you should see" table, and take the screenshots marked Image.]

The lamps on PO-1042 are settled. Day 13 issued debit note DN-2026-0001, day 24's approval says the AP clerk read the numbers and agreed: 5 short, 110.00 USD.

Now someone has to tell Foshan Lianyi. In a letter their accounts team will read, in English and in Chinese, with the note number, the invoice, the five lamps and the amount, and nothing else.

That letter is exactly what language models are good at. It is also the company speaking to a supplier, in writing, and it can't be unsent. So the agent writes it, and a person sends it.

The same inbox will one day receive the most expensive email an importer ever gets: "Please note our bank account has changed. Kindly remit the balance to the new account below." Today that email meets rules, not an agent.

This is day 25 of TrueMargin, a 30-day build of an importer's back office on AWS.

## What can go wrong in a supplier letter

A friendly, fluent, wrong letter is worse than no letter. The ways it goes wrong:

- **A number that isn't true.** The agent writes "6 lamps" or "USD 120". The supplier disputes it, and now you are arguing about your own letter.
- **A number that isn't there.** The Chinese version drops the note number. Their accounts team can't match it.
- **A promise.** "We will pay the remaining balance on Friday." Nobody decided that.
- **Bank details.** Any account number in an outbound letter is a mistake or a fraud waiting to be copied.
- **The wrong person.** The address came from a signature in an email thread, not from the supplier master.
- **Unread.** It went out because a workflow fired.

## What I built

![TrueMargin day 25](../diagrams/day25-the-agent-writes-the-email-a-person-presses-send.png)

```
Inbox (Cognito) -> POST /exceptions/{id}/letters  {kind: debit_note}
                   checks the kind and the facts -> 202, invokes comms-worker
comms-worker    -> AgentCore Runtime: truemargin_supplier_comms
                     Gateway (JWT) -> comms-tools Lambda
                       get_letter_facts   facts + their hash
                       save_draft         checked, stored, or the problems back
                -> comment on the exception: "Debit note drafted for a person to read and send."
Inbox           -> GET  /exceptions/{id}/letters   the draft, side by side with the facts
                -> POST /letters/{id}/send          edits, checked again; To from the supplier master
                   SES v2 SendEmail (From pinned) -> "sent", or "send_failed" for the same person
                -> POST /letters/{id}/reject       with a reason

S3 mail/ (day 2) -> EventBridge -> mail-screen Lambda
                   asks to pay a new account? -> vendor_bank_change for the controller
                                                + the payee is held in the payment run
```

New code:

- `truemargin/comms/letters.py`: the three kinds of letter, their facts, and the checks.
- `truemargin/comms/bank_change.py`: the screen for bank-change emails, in English and Chinese.
- `truemargin/comms/tools.py`, `agent_contract.py` and `agents/supplier_comms`: the agent and its two tools.
- `db/comms_repo.py` and `db/migrations/V027__supplier_comms.sql`: supplier contacts, letters, bank-change reports.
- `lambdas/comms_tools`, `lambdas/comms_api`, `lambdas/mail_screen`, and the `SupplierComms` construct.

## How it works (follow the numbers)

1. The clerk opens the lamps and asks for a debit note letter. The API checks that this exception type takes that kind, and that the facts exist. No approved debit note yet: 409, "debit_note_ref, amount missing".
2. A worker Lambda calls the agent on its own AgentCore Runtime. The agent has exactly two tools.
3. `get_letter_facts` returns the facts and a hash: the note number and amount from day 13's approved note, the invoice from the documents, the short lines from day 12's variance, and the language (`en+zh` for a supplier in China).
4. The agent writes both versions and calls `save_draft` with the hash. The tool checks the draft. If it fails, nothing is stored and the agent gets the list of problems. It has 6 tool calls in total.
5. The worker leaves a comment on the exception, so the clerk sees a draft is waiting.
6. The clerk reads the draft next to the facts, edits if they want, and presses send. The edits are checked again, the address is copied from the supplier master, and SES sends it.

## The facts come from the records

The agent never decides what the letter says is true. It asks, and the records answer.

For a debit note, the number and amount come from day 13's `matching.debit_note`: the newest note for this exception that a person approved. If day 13 hasn't issued one, they come from the day 24 approval where the clerk filled them in. If neither exists, there are no facts, and there is no letter.

Each set of facts has a hash. `save_draft` takes the hash the agent was given. If someone edited the exception between the two calls, the hash no longer matches and the draft is refused: "the facts changed; read them again". The agent can't write a letter about yesterday's numbers.

## The checks

Every draft is checked before it is stored, in each language:

- Every anchor appears exactly: `DN-2026-0001`, `LY-CI-260918`, `110.00 USD`, the PO, the SKU and the count.
- No number appears that isn't in the facts. "6 lamps" fails. So does "within 30 days".
- No bank details: no IBAN, no SWIFT, no "account number", no 账号 or 开户行.
- No payment dates or promises: "we will pay", "付款日期".
- No links, no email addresses.
- A supplier in China gets English and Chinese. Anyone else gets English only, and a Chinese version is refused.

These are plain functions, with 23 unit tests. They are the reason I can let a model write to a supplier at all.

A person's edits go through the same checks with one difference: a person may add a number the facts don't hold. The clerk may know from a phone call that the lamps came in 19 cartons, and that's their call to make. A person may not add bank details, links or promises.

## The gotcha: who is the letter to?

The first version took the recipient from the email that came with the invoice. It's the obvious place: the supplier wrote to us, we reply.

It is also the attack. Whoever can send an email that looks like Foshan Lianyi's can make the reply go to them, with the debit note and the invoice attached. A Reply-To header is all it takes.

So the agent never names a recipient. Neither tool takes one. When a person presses send, the API copies the address from `master.supplier_contact`, picking the role the letter is for (accounts for a debit note), and the database refuses any address that isn't an active contact of that supplier. A contact is entered by a person, and the row says who.

A supplier with no contact on file can't be written to. That is on purpose.

## A draft is a record

`ops.supplier_letter` keeps two sets of text: what the agent drafted and what the person sent. A trigger refuses to change the draft columns, ever. `edited` says whether the two differ. Once a person approves a send, what they approved never changes either.

That gives you, a year from now, the answer to "did the agent write that, or did Ana?".

Only one letter per exception and kind is live. Asking again supersedes the old draft.

## Sending, and what happens when SES says no

The comms API is the only Lambda that can send email, and only from one address: its role has `ses:SendEmail` on that identity with `ses:FromAddress` pinned. The agent's role can call the model and write logs. The worker, the tools Lambda and the screen can't send anything.

The send is three steps. Mark the letter `sending` with who approved it and what they approved. Call SES. Mark it `sent` with the message id, and comment on the exception.

If SES refuses (an unverified address, a sandbox limit), the letter goes to `send_failed`, and only the same person can retry it. A retry by someone else would be a second approval of something they didn't read.

If the Lambda dies between `sending` and SES's answer, the letter stays `sending`. Nothing retries it. Maybe it went, maybe it didn't, and sending a debit note twice is worse than a person checking the SES logs.

## The other email: "our bank account has changed"

Day 21 made `vendor_bank_change` the controller's exception: it closes only with evidence of a call-back on a number from the vendor master. Nothing created it yet.

Day 2 already stores every inbound email under `mail/`. Today a second EventBridge rule sends each one to `mail-screen`, which looks for any request to pay somewhere new: "new bank account", "updated remittance details", "please remit to", 更改银行账户, 新账户. If it finds one, it:

- raises `vendor_bank_change` for the controller, with the call-back number from the supplier master (never from the email);
- notes what makes it worse: a Reply-To on another domain, a sender not on file, SPF or DKIM failing, "urgent", an account number in the body;
- stores a redacted excerpt. The database refuses an excerpt with five digits in a row, so no account number is kept anywhere.

And day 26's payment run gets one more hold, `bank_change_reported`: nothing is proposed to that payee while the exception is open.

Why rules and not the agent? Because the job is to be suspicious of persuasive text, and a model is the thing persuasive text works on. A screen that flags too much costs the controller a phone call. A model that is talked into "this one looks legitimate" costs the balance on a container.

Nothing here writes a new bank account. A person enters it after the call-back, under day 26's rules.

## Testing it without AWS

73 new tests:

- The checks: a clean letter in both languages passes; a wrong count, an invented number, an account number, a promise, a link, a missing note number in the Chinese version each fail with a reason.
- The screen: English and Chinese bank-change emails are flagged, an ordinary invoice email passes, the suspicious signals are found, and the excerpt never keeps an account number.
- Against Postgres: the lamps' letter names DN-2026-0001 and 110.00 USD from day 13's approved note; changed facts refuse a draft; the draft never changes; only an active contact can receive a letter; a failed send waits for the same person; a flagged email raises one exception and holds the payee.
- The Lambdas, with fake SES and Lambda clients: the tools Lambda acts as the agent, the API asks the agent and a person sends, the worker comments, the screen flags once.
- The stack: only the comms API can send email, from one address; the agent role can't reach the database, payments or SES; the Gateway has one target.
- The stack size: day 25 is a nested stack, because the app stack passed CloudFormation's 500-resource limit with it inline. A test keeps the app stack under 500.

## Deploy and see it working

```bash
pytest
npx cdk deploy --all -c letters_from=accounts@your-domain.com
```

Verify that address in SES first, and add Foshan Lianyi's accounts contact in the supplier master. Then approve the lamps' debit note (day 13) and open them in the inbox.

| You try | What should happen |
| --- | --- |
| Ask for a letter before the note is approved | 409: debit_note_ref, amount missing |
| Ask for a debit note letter | 202, then "Debit note drafted for a person to read and send." on the exception |
| Open the letter | English and Chinese, DN-2026-0001 and 110.00 USD in both |
| Add "we will pay on Friday" and send | 422 with the problem; nothing sent |
| Send it | Status sent, an SES message id, a comment naming who approved it |
| Drop a "new bank account" email in `mail/` | A vendor_bank_change exception for the controller; the payee held in the next payment run |

[Image: letter-panel.png - the lamps' letter, English and Chinese, next to the facts]

[Image: bank-change.png - the controller's exception from a bank-change email]

## Close

The agent is good at the letter. It is not trusted with the numbers, the recipient or the button, and it never reads the email that asks you to pay somewhere new.

Tomorrow: day 26, the payment run, and why the agent can't pay anyone.

What does your agent decide that a person should?
