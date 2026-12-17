# Port the Ledger Rules Into the Database - a Double-Entry Ledger for an Importer on Aurora PostgreSQL

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 16, post the two deposits, try the mistakes in the "What you should see" table, and take the screenshots marked Image.]

Oakline paid Foshan Lianyi a $4,152.00 deposit for PO-1042.

The Lambda that booked it timed out after the database had committed. The caller retried. Now the books show $8,304.00 of deposits on a $13,840.00 order, and the bank shows one wire.

Nobody notices until the 70% balance is paid and the supplier account says Foshan still owes Oakline $4,152.00 of tables.

This is day 16 of TrueMargin, a 30-day build of an importer's back office on AWS. Days 1 to 15 followed the goods: the PO, the invoices, the container, the receipt. Days 16 to 20 follow the money. Today is the ledger every later number sits on: double entry, a chart of accounts for an importer, and rules that the database enforces, so a retry, a bug or a tired person at 11 p.m. can't book something that doesn't add up.

## Double entry in one page

Every business event changes at least two accounts. Paying a deposit takes money out of the bank and gives Oakline a claim on the factory. Double entry writes both halves as one journal entry:

| Account | Debit | Credit |
| --- | ---: | ---: |
| 1200 Supplier deposits | 4,152.00 | |
| 1000 Cash - Mercury checking | | 4,152.00 |

Three rules make it work:

1. **Every entry has at least one debit and one credit.**
2. **Debits equal credits.** If they don't, something was left out.
3. **Nothing is edited.** A wrong entry is cancelled by its mirror image (a reversal), and the right one is posted. The history stays.

"Debit" doesn't mean "more" and "credit" doesn't mean "less". Each account type has a normal side, where its balance grows:

| Type | Grows with | Example |
| --- | --- | --- |
| Asset | Debit | Cash, Goods in transit, Inventory |
| Expense | Debit | Cost of goods sold, FX loss |
| Liability | Credit | Accounts payable, Accrued freight |
| Equity | Credit | Owner's equity |
| Revenue | Credit | Product sales |

A contra account sits on the other side of its type. Sales discounts are revenue, but they grow with debits, because they reduce sales.

Rule 2 is the useful one. The total of all debits always equals the total of all credits, so a trial balance that doesn't balance means a bug, not a matter of opinion.

## A chart of accounts for an importer

A generic small-business chart has "Inventory" and "Cost of goods sold". An importer needs more, because money and goods move at different times:

| Code | Account | Why an importer needs it |
| --- | --- | --- |
| 1200 | Supplier deposits | The 30% T/T deposit is paid weeks before the goods are Oakline's. It's a prepayment, not inventory |
| 1210 | Supplier deposits - CNY | The same, paid in yuan to Dongguan Brightway |
| 1300 | Goods in transit | Under FOB, the goods are Oakline's once loaded in Yantian (day 1). They're on the water, not in the warehouse |
| 1310 | Inventory | In the warehouse, at landed cost |
| 1320 | Supplier claims receivable | The 5 lamps Foshan didn't pack (day 3): Foshan owes $110.00 |
| 2010 | Accounts payable - CNY | The 70% balance owed to Brightway, in yuan |
| 2100 | Accrued freight | Freight owed before the bill arrives. Oakline's final freight bill comes three weeks after the first sales |
| 2110 | Accrued duty and customs fees | Duty, MPF and HMF estimated at departure, before the entry summary |
| 5010 | Landed cost variance | Final freight and duty minus the estimate, for units already sold (day 19) |
| 7000 / 7010 | FX (gain) loss, realized and unrealized | The yuan moved between the invoice and the payment (day 18) |

TrueMargin's chart has 24 accounts. It lives in `truemargin/ledger.py` as data, the migration inserts the same rows, and a test fails if the two ever differ.

## One currency for the books, two for a yuan payable

Oakline keeps its books in US dollars, its functional currency. Dongguan Brightway invoices in yuan. So what is "the amount" of a line on Accounts payable - CNY?

Both. Oakline owes CNY 31,010.00. That number doesn't change until Oakline pays. Its value in dollars changes every day the rate moves. So every line keeps two amounts:

- `amount_minor`: in the account's own currency (CNY 31,010.00 is `3101000`)
- `functional_minor`: the same line in USD at the rate on the day it was booked

A USD line has one amount, and the database checks that the two columns are equal. Entries balance in USD. Day 18 uses the yuan column to revalue what's still owed at month end and to work out the realized gain or loss when it's paid.

Each account has exactly one currency. A dollar line can't land on the yuan payable: the line's `(account_code, currency)` is a foreign key to the account's `(code, currency)`.

Rates are quoted the way the bank and the ECB quote them: yuan per dollar. The conversion rounds once, half-even, to the cent:

| Yuan | Rate (CNY per USD) | USD |
| ---: | ---: | ---: |
| 13,290.00 (PO-1043 deposit) | 7.1250 | 1,865.26 |
| 31,010.00 (PO-1043 balance) | 7.1600 | 4,331.01 |

These rates are illustrative. Day 18 brings in real daily rates.

## Rules from a payments ledger, ported

I built a double-entry ledger for a payments system before (ddd-fintech, the A1 ledger). The rules carried over almost one for one. Where each rule lives now:

| Rule | Where it's enforced |
| --- | --- |
| At least two lines, both sides present | Python `validate()`, and a deferred constraint trigger at commit |
| Debits equal credits | Same two places; the trigger compares USD sums |
| Amounts positive, the side says which way | `CHECK (amount_minor > 0)` |
| A line is in its account's currency | Composite foreign key `(account_code, currency)` |
| Journal is append-only | `BEFORE UPDATE OR DELETE` and `BEFORE TRUNCATE` triggers that raise |
| A retry books once | `idempotency_key UNIQUE` plus a SHA-256 of the request |
| One reversal per entry, and it must mirror | `reversal_of UNIQUE`, and the commit trigger compares the lines |
| Balances aren't stored | A view sums lines; nothing to drift |

One rule changed. A1 balances each currency separately, because a payments ledger moves money between currencies through an FX clearing account. An importer doesn't hold yuan. It owes yuan and pays them with dollars. So TrueMargin balances in USD and keeps the yuan as the second amount on the line. ADR 0016 has the reasoning.

## The running example

Oakline's two POs from day 1:

- PO-1042 to Foshan Lianyi, USD 13,840.00. Deposit 30%: $4,152.00, paid Sep 5.
- PO-1043 to Dongguan Brightway, CNY 44,300.00. Deposit 30%: CNY 13,290.00, paid Sep 8.

Today's two entries:

| Entry | Account | Debit | Credit |
| --- | --- | ---: | ---: |
| PO-1042 deposit, Sep 5 | 1200 Supplier deposits | 4,152.00 | |
| | 1000 Cash - Mercury | | 4,152.00 |
| PO-1043 deposit, Sep 8 | 1210 Supplier deposits - CNY (CNY 13,290.00) | 1,865.26 | |
| | 1000 Cash - Mercury | | 1,865.26 |

The yuan deposit isn't revalued at month end. It's a prepayment: Brightway will settle it with throws, not with cash. Only 2010, the yuan payable, carries the revalue flag.

Tomorrow (day 17), these deposits move into Goods in transit when the container is loaded, and the entries come from events instead of a person typing them.

## What I built

![TrueMargin day 16](../diagrams/day16-a-double-entry-ledger-in-postgres.png)

- **`truemargin/ledger.py`**: pure Python. The chart, `Line`, `Entry`, `validate()`, `to_functional()`, `reverse()`, the trial balance. No AWS imports.
- **Migration V005**: the `ledger` schema. `account`, `journal_entry`, `journal_line`, the append-only triggers, the commit check, the balance view, and the chart.
- **`db/ledger_repo.py`**: posting with idempotency, reading back, reversal, trial balance by date and by PO or shipment.
- **Ledger API Lambda** on the existing HTTP API, IAM auth:
  - `POST /journal-entries` with an `Idempotency-Key` header
  - `GET /journal-entries/{entryId}`
  - `POST /journal-entries/{entryId}/reversals`
  - `GET /trial-balance?as_of=2026-09-30`

There is no PUT and no DELETE route, and a test checks that.

## How it works (follow the numbers)

1. On deploy, the CloudFormation custom resource runs the migrator.
2. The migrator applies V005 through the Data API: tables, triggers and the 24-account chart.
3. The controller sends a signed request with an idempotency key, such as `manual:deposit:PO-1042`.
4. The Lambda parses the body, runs `validate()`, and hashes the entry.
5. It posts the entry and its lines in one transaction. At commit, Postgres checks the entry again.
6. From day 17, business events post through the same function, with the event's ID in the key.

## The key code

### The balance check runs at commit

The lines of an entry are inserted one by one. After the first line, the entry doesn't balance yet. So the check can't be a row trigger that fires right away. It's a constraint trigger, deferred to commit:

```sql
CREATE CONSTRAINT TRIGGER journal_line_checked AFTER INSERT ON ledger.journal_line
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger.check_entry();
```

`check_entry()` sums the entry's lines by side, in USD:

```sql
IF v_debit <> v_credit THEN
    RAISE EXCEPTION 'journal entry % does not balance: debits % and credits % (USD minor units)',
        v_entry, v_debit, v_credit USING ERRCODE = 'check_violation';
END IF;
```

The same trigger also fires on `journal_entry` itself, so an entry with no lines at all is refused too.

Python checks the same rules first, with a clearer message ("debits 4,152.00 and credits 4,125.00 differ by 27.00"). The trigger is there for the code path that skips Python: a hotfix script, a psql session, a bug.

### Append-only, whoever asks

```sql
CREATE FUNCTION ledger.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the journal is append-only: % on ledger.% is not allowed; post a reversal', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'check_violation';
END;
$$;
```

It's attached `BEFORE UPDATE OR DELETE` per row and `BEFORE TRUNCATE` per statement, on both tables. A row trigger doesn't fire on TRUNCATE, so the statement trigger matters.

### A retry books once

The key names the business event, not the request. The hash says what the entry said:

```python
rows = tx.execute("""
    INSERT INTO ledger.journal_entry (idempotency_key, request_hash, entry_date, description, ...)
    VALUES (:key, :hash, :d, :descr, ...)
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING id""", {...})
if not rows:
    first = tx.execute("SELECT id, request_hash FROM ledger.journal_entry WHERE idempotency_key = :k", ...)[0]
    if first["request_hash"] != h:
        raise KeyReused(...)
    return Posted(int(first["id"]), True)
```

Three outcomes:

| Same key? | Same content? | Result |
| --- | --- | --- |
| No | - | New entry, 201 |
| Yes | Yes | The first entry, 200 with `Idempotent-Replayed: true` |
| Yes | No | 409. That's a bug or a forged replay, never a retry |

That last row matters. Without the hash, a second deposit of $4,125.00 under the same key would quietly return the first one, and the typo would look like it was saved.

### A reversal mirrors its entry

`reversal_of` is `UNIQUE`, so an entry can be reversed once. The commit trigger also checks that the reversal is the original with debit and credit swapped, line for line, using `EXCEPT ALL` both ways. A "reversal" of $100 against a $4,152 entry is refused.

## The gotcha: `NEW` has no field `entry_id`

The commit check fires from two tables. My first version picked the entry ID in one line:

```sql
v_entry bigint := CASE WHEN TG_TABLE_NAME = 'journal_entry' THEN NEW.id ELSE NEW.entry_id END;
```

Every insert failed with `record "new" has no field "entry_id"`. PL/pgSQL resolves both branches of the `CASE` against the row type, even the branch that isn't taken. On `journal_entry`, `NEW` has no `entry_id`. The fix is an `IF` statement, where each branch is only planned when it runs:

```sql
IF TG_TABLE_NAME = 'journal_entry' THEN
    v_entry := NEW.id;
ELSE
    v_entry := NEW.entry_id;
END IF;
```

## Testing it without AWS

The database tests run against a real Postgres 16, with the same migrations the Data API applies. They insert straight into the tables, skipping the Python checks, to prove the database stands on its own:

- an entry of $4,152.00 against $4,125.00 fails at commit, and nothing is left behind
- an entry with two debits and no credit fails
- a dollar line on the yuan payable fails on the foreign key
- `UPDATE`, `DELETE` and `TRUNCATE` on either table fail
- a second reversal of the same entry fails, and so does a reversal that doesn't mirror
- the chart in the database equals the chart in code

The unit tests use Hypothesis: any set of debits against one credit of their sum validates, and any non-zero difference is refused. The API handler is tested end to end on the same database.

The whole suite (322 tests) runs in about 15 seconds.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
awscurl --service execute-api -X POST -H "Idempotency-Key: manual:deposit:PO-1042" -d @tests/fixtures/ledger/deposit_po1042.json "$API_URL/journal-entries"
awscurl --service execute-api -X POST -H "Idempotency-Key: manual:deposit:PO-1043" -d @tests/fixtures/ledger/deposit_po1043.json "$API_URL/journal-entries"
awscurl --service execute-api "$API_URL/trial-balance?as_of=2026-09-30"
```

What you should see:

| You try | What should happen |
| --- | --- |
| Post the PO-1042 deposit | 201, `debits` and `credits` both `4152.00` |
| Post it again with the same key | 200, header `Idempotent-Replayed: true`, the same `id` |
| Same key, amount changed to 4125.00 | 409, the key was used for a different entry |
| Post the PO-1043 deposit | 201, the 1210 line shows `amount_minor` 1329000 (CNY) and `functional_minor` 186526 (USD) |
| A dollar line on account 2010 | 422, account 2010 is kept in CNY |
| Debits and credits differ | 422, "differ by" and the amount |
| `GET /trial-balance?as_of=2026-09-30` | `balanced: true`, total debits `6017.26`, cash `-6017.26` on its debit side |
| `POST /journal-entries/{id}/reversals` | 201, `reversal_of` set; a second reversal with another key is 409 |
| In psql, `UPDATE ledger.journal_line SET amount_minor = 1` | Error: the journal is append-only |

[Image: trial-balance.png - the GET /trial-balance response after both deposits]

[Image: replay.png - the second POST with Idempotent-Replayed: true]

[Image: psql-append-only.png - the UPDATE refused in the query editor]

Cost: one more Lambda, called a few times a day. The ledger is three tables on the Aurora cluster from day 1, which still pauses at 0 ACU when nobody is working.

## Close

A ledger is a list of facts that add up. Today the database refuses anything that doesn't: an entry that doesn't balance, a second booking of the same event, an edit to history.

The $4,152.00 deposit can be retried as often as the network likes. It's on the books once.

Tomorrow: the deposits move to Goods in transit when the container is loaded in Yantian, freight and duty are accrued before anyone bills them, and the entries come from events, not from a person.

How does your team fix a wrong entry: edit it, or reverse it?
