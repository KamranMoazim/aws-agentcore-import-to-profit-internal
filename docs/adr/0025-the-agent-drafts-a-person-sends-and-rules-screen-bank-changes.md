# 0025: The agent drafts and a person sends; rules, not the agent, screen bank-change emails

Status: accepted, day 25

## Context

After day 24, the lamps on PO-1042 have an approved debit note: 5 short, 110.00 USD. Someone has to tell Foshan Lianyi, in a letter their accounts team reads, in English and Chinese. Short-shipment claims and "where is my container" inquiries are the same kind of work. PLAN.md gives the supplier comms agent the drafting and keeps the sending with a person: an email to a supplier is the company speaking, and it can't be taken back.

The same inbox receives the most expensive email an importer gets: "our bank account has changed, please pay the balance to this new account". Day 21 made `vendor_bank_change` the controller's exception, closed only by a call-back on a number from the vendor master. Nothing yet turned such an email into that exception, or stopped day 26's payment run from paying the supplier while it was open.

Questions: what the agent may do, how a draft is made safe to put in front of a person, who the letter goes to, and what reads the inbound mail for bank changes.

## Options

1. **The agent sends, within limits.** A send tool that only takes a draft that passed the checks. Fast, but the company's voice goes out unread, and a wrong number in a debit note is a dispute.
2. **The agent drafts into the inbox; a person sends from there.** The agent has no send tool and never chooses a recipient. The address comes from the supplier master when a person presses send.
3. **The agent drafts into a mail client.** Drafts in a shared mailbox. Simple for the clerk, but the draft leaves TrueMargin before anyone checks it, and the record of who sent what is the mail server's.

For the bank-change screen:

1. **The comms agent reads inbound mail and decides.** A model that can be talked into "this one is legitimate" is the wrong thing to put between an email and a payment.
2. **Rules flag, a person decides.** A small set of patterns in English and Chinese flags any email that asks to pay somewhere new; the flag raises the controller's exception and holds the payee.

## Decision

- **Option 2 for letters.** The agent has two tools behind its own Gateway: `get_letter_facts` and `save_draft`. Neither sends; neither takes a recipient. The agent's role can call the model and write logs, nothing else: no SES, no database, no payments, no memory.
- **The facts come from the records, not the agent.** A debit note's number and amount come from day 13's approved note (`matching.debit_note`) when there is one, otherwise from the day 24 approval that filled them in. The invoice comes from the documents, the short lines from day 12's variance. `get_letter_facts` returns them with a hash; a draft has to name the hash, so a draft written on facts that changed is refused.
- **Every draft is checked before it is stored.** Each reference and amount appears exactly, in each language; no number appears that isn't in the facts; no bank details, payment dates or promises, links or email addresses, in English or Chinese. A Chinese supplier (by country) gets both versions; anyone else gets English only. A draft that fails is not stored: the agent gets the problems back and tries again, up to a budget of 6 tool calls.
- **A draft never changes.** `ops.supplier_letter` keeps the agent's text in columns a trigger refuses to update, and keeps what was sent in separate columns, with `edited` saying whether they differ. A new draft supersedes the old one; only one live letter per exception and kind.
- **A person sends.** `POST /letters/{id}/send` is a Cognito-authenticated person with the exception's owner role or the controller, never whoever drafted it. Their edits are checked again, with one relaxation: a person may add a number the facts don't hold (a carton count from a phone call), but never bank details, links or promises. The recipient is copied from the supplier master (`master.supplier_contact`, by role: accounts for a debit note) at that moment, and the database refuses any address that isn't an active contact of that supplier.
- **One Lambda can send email, from one address.** The comms API's role has `ses:SendEmail` on the From identity, with `ses:FromAddress` pinned. The agent, its worker, the tools Lambda and the mail screen have none.
- **A failed send waits.** SES refusing leaves the letter `send_failed`; only the person who approved it retries it, or anyone with the role rejects it with a reason. A crash between `sending` and SES's answer leaves the letter `sending`; nothing retries it by itself, because sending twice is worse than a person checking.
- **Option 2 for bank changes.** `lambdas/mail_screen` reads every `mail/` object (its own EventBridge rule, next to day 2's), flags an email that asks to pay a new or changed account, and raises `vendor_bank_change` for the controller with the call-back number from the supplier master in the detail. It also notes what makes the email more suspicious: a Reply-To on another domain, a sender not on file, failed SPF or DKIM, urgency, an account number in the body.
- **No account number is kept.** The report stores a redacted excerpt; the database refuses an excerpt with five digits in a row. Nothing here writes `ops.payee_account`: a new account is entered by a person after the call-back, under day 26's rules.
- **Payments are held while it is open.** Day 26's payment run gets one more hold, `bank_change_reported`, for any payee with an open `vendor_bank_change` exception. Closing it still needs day 21's call-back evidence.

## Consequences

- The lamps' debit note goes to Lisa Chen in Foshan's accounts team, in English and Chinese, after the AP clerk reads it, with the number DN-2026-0001 exactly as day 13 issued it.
- An agent that invents a carton count, mentions a payment date, or writes a bank account is caught before anyone sees the draft. A person who adds the same thing is caught before it goes.
- A supplier with no contact in the master can't be written to. That is deliberate: someone enters the contact first, and the entry says who.
- The screen will flag some honest emails (a supplier announcing a new bank to everyone). Each costs the controller a call. The screen is not a fraud model, and a quiet miss is possible if the email avoids every pattern; the payment run's own rule (day 26: a changed account is verified by call-back before anything is paid to it) is the second line.
- The comms Gateway has no Cedar policy engine. Its one target has two tools and neither can send, so the policy would add little today; day 29's hardening can add one.
- Day 25 is a nested stack inside the app stack (`TrueMarginApp/Comms`). With it inline the app stack had 502 resources, over CloudFormation's 500; now the app stack has 479 and the nested one 26. The letter routes stay on the inbox API in the parent. The next day that adds much to the app stack should be nested too.
- Day 24's `ExceptionApproved` event is not consumed: a person asks for the letter from the exception, so nothing goes out because an event fired.
- Nothing was deployed. The letter checks, the screen and the database rules are tested locally (Postgres for the database); the Lambdas are tested with fake SES and Lambda clients; the stack is synthesized and its IAM checked. The agent itself, the Runtime, the Gateway, SES and the EventBridge rule have not run on AWS.
