# 0016: A double-entry ledger in Postgres, enforced at commit, balanced in USD with the foreign amount on the line

Status: accepted, day 16

## Context

Days 17 to 20 post journal entries from events (deposit paid, loaded on board, duty filed, received, sold), revalue yuan payables, compute order margins, and sync to QuickBooks. All of them need one ledger that cannot hold an entry that doesn't balance, cannot book the same business event twice, and keeps history instead of editing it.

Oakline's books are in USD. Dongguan Brightway invoices in CNY, so some liabilities are owed in yuan and must be revalued at month end (day 18). Deposits to Brightway are paid in yuan too, but they are settled in goods.

The A1 ledger in ddd-fintech solves the same integrity problems for a payments system: append-only triggers, a deferred balance check at commit, an idempotency key with a request hash, `reversal_of UNIQUE`, and a composite foreign key that keeps a line in its account's currency.

## Options

1. **Ledger in QuickBooks only**, TrueMargin posts straight to it. No local rules; every check depends on an outside API being up, and day 19's per-order margins would need QuickBooks queries.
2. **A1 as is**: balance per currency, cross-currency moves through an FX clearing account. Correct for a business that holds several currencies. An importer that only owes yuan would need clearing entries for every CNY invoice and a separate translation step.
3. **A1's rules, balanced in the functional currency.** Each line keeps the amount in its account's currency and the USD amount at the booking rate; entries balance in USD.

## Decision

Option 3.

- `ledger.account` (code, type, one currency, contra, revalue flag, generated normal side). `UNIQUE (code, currency)`; only a non-USD account can carry `revalue`. The 24-account chart is data in `truemargin/ledger.py` and rows in the migration; a test keeps them equal.
- `ledger.journal_entry` (idempotency key UNIQUE, SHA-256 request hash, entry date, source, `reversal_of UNIQUE`) and `ledger.journal_line` (side, currency, `amount_minor`, `functional_minor`, both positive; PO, shipment, supplier and SKU as dimensions for day 19 and reporting). `FOREIGN KEY (account_code, currency)` keeps a line in its account's currency; `CHECK (currency <> 'USD' OR amount_minor = functional_minor)`.
- **Append-only**: `BEFORE UPDATE OR DELETE` row triggers and `BEFORE TRUNCATE` statement triggers on both tables raise `check_violation`. Corrections are reversals.
- **Checked at commit**: a deferred constraint trigger on both tables requires at least two lines, both sides, USD debits equal to credits, and, for a reversal, the original's lines mirrored (`EXCEPT ALL` both ways). Python's `validate()` checks the same first, with clearer messages.
- **Idempotency**: `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING`; same key and same hash returns the first entry (`replayed`), same key and a different hash raises `KeyReused` (409). Keys name the business event (`manual:deposit:PO-1042`; from day 17, the event ID).
- **No stored balances.** `ledger.account_balance` is a view; balances by date, account, PO or shipment are sums of lines. Hundreds of entries a month keep that cheap, and nothing can drift.
- **Rates** are foreign units per 1 USD (how the bank and the ECB quote CNY). `to_functional` divides and rounds half-even to the cent once, in Python; the line stores the result.
- The yuan deposit account (1210) is not revalued: a prepayment is settled in goods, so it stays at historical rate. Only 2010 (AP - CNY) is revalued.
- The API (`POST /journal-entries`, `GET /journal-entries/{entryId}`, `POST .../reversals`, `GET /trial-balance`) is one Lambda on the existing IAM-authorized HTTP API, with Data API access only. There is no PUT or DELETE route.

## Consequences

- QuickBooks (day 20) becomes a copy of this ledger, not the source. A failed sync loses nothing.
- Balancing in USD means an entry that only moves yuan (a CNY payable settled by a CNY deposit) still needs a USD figure on each line; the difference between historical and current rates goes to an FX line. Day 18 posts those.
- `check_entry()` runs once per inserted line at commit, so an entry of n lines does n sums. Fine for tens of lines; a bulk import of thousands of lines per entry would want a statement-level check.
- A closed period (no posting into a month already reported) is not enforced yet. Day 20 adds it with the QuickBooks close.
- The CNY rates in the examples (7.1250, 7.1600) are illustrative until day 18 records real daily rates.
- No outside API was added today, so there is no sandbox to set up. Nothing was deployed; `cdk synth` (through the infra tests) and 322 tests pass.
