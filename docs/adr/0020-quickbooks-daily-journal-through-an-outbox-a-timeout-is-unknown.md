# 0020: One QuickBooks journal per day, sent from an outbox, where a timeout means "unknown" and is looked up before anything is sent again

Status: accepted, day 20

## Context

TrueMargin's ledger (days 16 to 19) is the books of record for landed cost and margin. The accountant works in QuickBooks Online: the tax return, the bank feeds, the reports the bank asks for. QuickBooks has to hold the same numbers, or the margin TrueMargin reports and the profit the accountant files drift apart.

The hard case is not the happy path. On Dec 28, 2026 the Bluewater Freight bill and its true-up post, and that night TrueMargin sends QuickBooks a journal for $4,485.00. The HTTPS call times out. Three things could have happened:

- QuickBooks never got the request.
- QuickBooks saved the journal and the answer was lost on the way back.
- QuickBooks is still working on it.

A retry that guesses "never got it" posts $4,485.00 twice, and nobody notices until the A/P aging for Bluewater is $4,485.00 too high. A run that guesses "saved it" and moves on loses the bill.

## Options

What to send:

1. **Every ledger entry as its own journal.** QuickBooks then mirrors TrueMargin line by line: 15 journals for December, hundreds a month later, each one a call that can fail.
2. **One summary journal per day,** netted by QuickBooks account (and vendor where A/P needs one), with the TrueMargin entry ids in the note. QuickBooks holds the totals; TrueMargin holds the detail.
3. **Per-document sync** (Bill, Invoice, SalesReceipt objects). Richer in QuickBooks, but TrueMargin's postings (landed cost, true-ups, FX) aren't documents, and two systems would each think they own A/P.

What to do on a timeout:

1. **Retry with a new request.** Doubles on a lost answer.
2. **Retry with the same `requestid`.** QuickBooks answers a repeated requestid with the first response instead of doing the work again. That covers a lost answer, but only as long as QuickBooks remembers the requestid, which isn't documented [confirm].
3. **Look the journal up first** by its DocNumber, and only send again (with the same requestid) when it isn't there.

## Decision

Option 2 for what to send, option 3 plus the same requestid for a timeout.

- **The outbox.** `integration.outbox` gets one row per day: the journal as JSON, its DocNumber `TM-YYYYMMDD-NN` (QuickBooks allows 21 characters), and a requestid `truemargin-<doc>-<16 hex of the payload hash>` (QuickBooks allows 50). Both are fixed when the row is written; a trigger refuses any change to the body, and any change at all once the row is `sent`. Every ledger entry in the summary is claimed in `integration.synced_entry` in the same transaction, under the posting lock, so an entry is in exactly one journal. Claims, attempts and the go-live date are append-only.
- **Two steps per run.** The `truemargin-qbo-sync` Lambda runs every hour from EventBridge Scheduler. `build` summarizes every unclaimed entry dated on or before yesterday (New York time). `send` works through rows in `pending` or `unknown`, oldest first. No database transaction is open while QuickBooks is being called; the row's state moves only after QuickBooks has answered, and every call leaves a `sync_attempt` row.
- **States.** `pending` → `sent` on a 200. A timeout, a dropped connection or a 5xx on the create makes the row `unknown` and stops the run. On the next run an `unknown` row is looked up by DocNumber first. A journal whose PrivateNote has our requestid, with the same date and total, marks it `sent` (`found`). Nothing found: send again with the same requestid. Something with our number that isn't ours (QuickBooks doesn't keep DocNumber unique, and a person can type `TM-20261228-01` too): `held` and raised to the AP clerk. A 4xx other than 401 and 429 is `failed` and raised. 429 stops the run and leaves the row `pending`.
- **Late entries.** An entry posted after its day was sent becomes that day's next journal, `TM-20261228-02`. Nothing that was sent is ever edited.
- **Go-live.** Nothing is built until a person invokes the Lambda with `{"start": "2026-12-01", "by": "<name>"}`, once. QuickBooks already holds everything dated before it. An entry dated before go-live but posted after it is raised to a person, not sent into history.
- **Closed books.** Before the first create of a run, QuickBooks' `Preferences.AccountingInfoPrefs.BookCloseDate` is read. A journal dated on or before it is `held` and raised; `{"release": "<doc>"}` sends it again once a person has reopened the period or moved the entry.
- **Mapping.** `integration.qbo_account_map` maps each TrueMargin account to a QuickBooks account, and `qbo_vendor_map` each supplier code to a QuickBooks vendor; A/P lines (2000, 2010) carry the vendor, which QuickBooks requires. A day with an unmapped account or vendor isn't built and is raised; other days go on. The company is not multicurrency, so the yuan payable (2010) maps to the same A/P account: the ledger already holds it in USD.
- **OAuth.** The access token lasts about an hour; the refresh token rotates, so the newest one is written back to Secrets Manager before it is used, and an old one stops working [confirm the lifetime: about 100 days, rolling]. A 401 refreshes once and repeats the same request. `invalid_grant` means a person has to connect QuickBooks again: the run stops and raises `qbo:reconnect`. The Lambda's reserved concurrency is one, so two runs never refresh at the same time and lose a token.

- **Exceptions.** Everything the sync hands to a person is raised in `ops.exception` as `sync_unconfirmed`, the type day 21's taxonomy names for day 20 (owner AP clerk, stage accounting), keyed so it is raised once: `qbo:unmapped:...`, `qbo:before_start:<entry>`, `qbo:period_closed:<doc>`, `qbo:not_ours:<doc>`, `qbo:rejected:<doc>`, `qbo:reconnect`.

## For Dec 28, 2026

Entries 13 (the Bluewater bill: Dr 2100 $4,200.00, Dr 1310 $285.00, Cr 2000 $4,485.00) and 14 (the true-up: Dr 5010 $4.02, Cr 1310 $4.02) become one journal:

| QuickBooks account | Debit | Credit |
|---|---|---|
| Accounts Payable (A/P), vendor Bluewater Freight | | 4,485.00 |
| Inventory Asset | 280.98 | |
| Accrued Freight | 4,200.00 | |
| Landed Cost Variance | 4.02 | |

## What is a stand-in

- **QuickBooks ids.** The account and vendor ids in the V016 seed are made up; a real company's ids come from its chart of accounts and vendor list.
- **Recordings.** `tests/fixtures/quickbooks/` was built from the documented v3 API and OAuth 2.0 shapes (`scripts/make_qbo_fixtures.py`), not recorded from a sandbox company: no Intuit developer account was created. The article's deploy steps make one.
- **[confirm]** `minorversion=75`; how long QuickBooks remembers a requestid; the refresh token's lifetime; that a journal dated inside the closed books is refused or needs a password (the sync holds it either way).

## Out of scope

- **Classes, locations, departments** and **multicurrency** in QuickBooks.
- **Reading back** what the accountant changes in QuickBooks. QuickBooks is downstream: a correction is an entry in TrueMargin, which sends it.
- **Webhooks and CDC** from QuickBooks.

## Consequences

- QuickBooks gets one journal per day, about 30 calls a month instead of hundreds, and a reviewer can tie each one to TrueMargin entries by the ids in its note.
- A lost answer costs one lookup on the next run, never a second journal. The tests drive both kinds of timeout: lost before QuickBooks saw it (sent again, once) and lost after it saved (found, not sent).
- A journal can wait (held, failed, unknown) without blocking the days after it, except a timeout, which stops the run so the order stays clear in QuickBooks.
- Nothing was deployed. `cdk synth` (through the infra tests) and the tests pass; pgvector-only tests from day 4 were not run locally.
