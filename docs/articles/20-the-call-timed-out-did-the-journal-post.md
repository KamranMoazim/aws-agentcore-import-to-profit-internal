# The Call Timed Out. Did the Journal Post? - Sending Books to QuickBooks Online Exactly Once on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS or against a QuickBooks company yet. Make an Intuit developer sandbox, deploy day 20, follow the deploy steps, check the "What you should see" table, and take the screenshots marked Image. The QuickBooks account and vendor ids in the migration are stand-ins until you map your sandbox's own.]

On the night of Dec 28, TrueMargin sent QuickBooks Online the day's journal: Bluewater Freight's bill, $4,485.00. The HTTPS call timed out after 30 seconds.

There are three possible stories:

- QuickBooks never got the request.
- QuickBooks saved the journal, and the answer got lost on the way back.
- QuickBooks is still working on it.

A retry that assumes the first one posts $4,485.00 twice. Bluewater's balance in A/P is now $8,970.00, and nobody notices until someone pays it.

A run that assumes the second one, and moves on, may have lost the bill.

This is day 20 of TrueMargin, a 30-day build of an importer's back office on AWS. Days 16 to 19 built the ledger: landed cost, FX, margin per order. Today it goes to QuickBooks, where the accountant works, and a timeout means "I don't know yet".

## What goes to QuickBooks

TrueMargin keeps the detail. QuickBooks gets the totals: one journal per day, netted per QuickBooks account.

On Dec 28 two entries posted. The bill (Dr Accrued Freight 4,200.00, Dr Inventory 285.00, Cr A/P 4,485.00) and the true-up from day 19 (Dr Landed Cost Variance 4.02, Cr Inventory 4.02). In QuickBooks they become one journal, `TM-20261228-01`:

| QuickBooks account | Debit | Credit |
| --- | ---: | ---: |
| Accounts Payable (A/P), vendor Bluewater Freight | | 4,485.00 |
| Inventory Asset | 280.98 | |
| Accrued Freight | 4,200.00 | |
| Landed Cost Variance | 4.02 | |

Inventory nets to $280.98: the $285.00 from the bill less the $4.02 the true-up moved to cost of sales.

Why per day, and not per entry:

- **Fewer calls.** About 30 journals a month instead of hundreds. Every call is a chance to time out.
- **One owner.** TrueMargin owns landed cost and margin. QuickBooks owns the tax return and the bank feeds. The journal's note lists the TrueMargin entry ids (13, 14), so the accountant can trace any number back.
- **A/P still works.** QuickBooks wants a vendor on every A/P line. The lines carry one, so Bluewater's balance in QuickBooks is right.

Three rules on top:

- **Go-live is a date a person sets.** Everything before Dec 1 is already in QuickBooks, typed by the accountant. Nothing older is sent.
- **Closed books stay closed.** A journal dated on or before QuickBooks' closing date waits for a person.
- **Nothing sent is ever edited.** A late entry for Dec 28 becomes `TM-20261228-02`.

## What I built

![TrueMargin day 20](../diagrams/day20-quickbooks-call-timed-out.png)

- **`truemargin/books_sync.py`**: nets a day's ledger lines into one journal, builds the DocNumber and the requestid, and decides whether a journal found in QuickBooks is ours. Pure Python, no AWS.
- **`integrations/quickbooks/client.py`**: the QuickBooks Online client. OAuth 2.0 refresh, `JournalEntry` create, query by DocNumber, the closing date. No SDK, just `urllib`.
- **Migration V016**: the `integration` schema. The account and vendor maps, the outbox, the claim on each ledger entry, every attempt, and the go-live date.
- **The QBO sync Lambda**, every hour from EventBridge Scheduler, with a reserved concurrency of one.

## How it works (follow the numbers)

1. EventBridge Scheduler starts the sync Lambda every hour.
2. It claims every ledger entry dated yesterday or earlier that no journal has yet, and writes one outbox row per day. The row holds the journal, its DocNumber and a requestid that never changes.
3. It refreshes the QuickBooks access token, and saves the new refresh token to Secrets Manager before using it.
4. For a row whose last call timed out, it asks QuickBooks for journals with that DocNumber first.
5. If ours isn't there, it creates it, with the same requestid as before.
6. A person sets the go-live date once, and releases a journal held by closed books.

## The key code

### A timeout is "unknown", not "failed"

The send loop treats a missing answer as its own state:

```python
call = "lookup" if row["state"] == UNKNOWN else "create"
try:
    if row["state"] == UNKNOWN:
        found = books_sync.judge(qbo.find_journals(doc), j, rid)
        if found.one:
            _sent(db, row, found.one, "lookup", "found")
            continue
        if found.ours or found.others:
            _hold(db, row, "lookup", "not_ours", ...)
            continue
        _attempt(db, row, "lookup", "not_found")
    je = qbo.create_journal(books_sync.body(j, rid), rid)
    _sent(db, row, je, "create", "created")
except Unknown as e:
    with db.transaction() as tx:
        if call == "create":
            _move(tx, row, UNKNOWN)
        _attempt(tx, row, call, "timed_out", detail=str(e))
    break
```

A timeout, a dropped connection or a 5xx is `Unknown`. The row becomes `unknown` and the run stops, so the next journal can't land before this one.

No database transaction is open while QuickBooks is being called. The row's state moves only after QuickBooks has answered. Every call leaves a row in `integration.sync_attempt`, which refuses UPDATE and DELETE.

### The same requestid, every time

QuickBooks takes a `requestid` on each write. Send the same one again and it answers with the first response instead of doing the work again. It allows 50 characters:

```python
def request_id(doc: str, phash: str) -> str:
    rid = f"truemargin-{doc.lower()}-{phash[:16]}"
    assert len(rid) <= REQUEST_ID_MAX
    return rid
```

`truemargin-tm-20261228-01-` plus 16 characters of the journal's hash. It's written to the outbox with the journal, and a trigger refuses any change to either.

### The refresh token rotates

A QuickBooks access token lasts an hour. Refreshing it can return a new refresh token, and then the old one stops working. Lose the new one and someone has to connect QuickBooks again.

```python
if res.status == 200:
    d = res.json()
    new = replace(c, refresh_token=str(d.get("refresh_token") or c.refresh_token))
    if new.refresh_token != c.refresh_token:
        self.store.save(new)
    self._creds = new
    self._access = str(d["access_token"])
```

The new token is saved to Secrets Manager before anything uses it. The Lambda's reserved concurrency is one, so two runs can never refresh at once and throw away each other's token. A 401 refreshes once and repeats the same request, same requestid. `invalid_grant` raises an exception in the queue from day 21: connect QuickBooks again.

## The gotcha: the lookup alone isn't enough

My first version had just the lookup: on a timeout, look for `TM-20261228-01`, and send again if it isn't there. Two holes.

**QuickBooks may still be working.** The lookup comes back empty, the resend goes out, and a moment later the first request finishes too. Two journals. That's why the resend carries the same requestid as the first try: if QuickBooks did save the first one, it answers with it.

**DocNumber isn't unique in QuickBooks.** The accountant can type `TM-20261228-01` on a journal of their own, and the lookup finds it. So a journal only counts as ours when its private note carries our requestid, and its date and total match:

```python
same = (rid in (je.get("PrivateNote") or "")
        and je.get("TxnDate") == j.txn_date.isoformat()
        and Decimal(str(je.get("TotalAmt", "0"))) == Decimal(j.total_minor).scaleb(-2))
```

Anything else with our number holds the row and goes to a person. Sending a second one would just make the mess bigger.

How long QuickBooks remembers a requestid isn't documented. The lookup covers the case where it has forgotten. The requestid covers the case where the lookup was too early. Together they hold.

## Testing it without AWS

I didn't create an Intuit developer account for this build, so nothing here has talked to a real QuickBooks company yet.

The QuickBooks responses in `tests/fixtures/quickbooks/` are built from the documented v3 API and OAuth 2.0 shapes by `scripts/make_qbo_fixtures.py`. A replay transport fails the test if the client makes any call out of order. So the recordings pin down the sequence too: the lookup before a resend, the refresh before a retried 401, the same requestid on both sends.

The contract tests drive the client through ten recordings: success, a timeout then found, a timeout then not found, a rotated token, a lost connection, closed books, a look-alike journal, a validation fault, 429 and 503.

The database tests post December through the posting and sales Lambdas, against Postgres 16, then sync:

- Dec 28 nets to the four lines above, $4,485.00
- the timeout then found sends one journal, the timeout then not found sends two requests with one requestid
- a whole month with a lost answer on Dec 9 ends with 8 journals in QuickBooks, not 9
- closed books hold the journal until it's released, an unmapped account holds back only its day
- a late entry on Dec 28 becomes `TM-20261228-02`, a late entry dated Nov 30 goes to a person
- attempts, claims and the go-live date can't be changed, and a sent journal can't be touched

The whole suite has 1,243 tests.

## Deploy and see it working

You need an Intuit developer account (free). It comes with a sandbox company. First deploy and replay December, as in day 19:

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
```

Then connect the sandbox:

1. On developer.intuit.com, create an app with the `com.intuit.quickbooks.accounting` scope. Under Keys and credentials (Development), copy the client id and secret.
2. Open the OAuth 2.0 Playground, pick the app and the accounting scope, connect your sandbox company and get tokens. Copy the refresh token and the realm id.
3. In the sandbox company, add the accounts Accrued Freight, Accrued Duty and Landed Cost Variance, and the vendors Foshan Lianyi Furniture, Dongguan Brightway Textiles, Bluewater Freight and Keystone Customs Brokerage.
4. In the Playground, run `select Id, Name from Account` and `select Id, DisplayName from Vendor` to get their ids.

Put the keys in the secret the stack made:

```bash
cat > qbo.json <<'EOF'
{"client_id": "<CLIENT-ID>", "client_secret": "<CLIENT-SECRET>", "realm_id": "<REALM-ID>", "refresh_token": "<REFRESH-TOKEN>", "environment": "sandbox"}
EOF
aws secretsmanager put-secret-value --secret-id truemargin/quickbooks --secret-string file://qbo.json
rm qbo.json
```

Map your sandbox's ids in the RDS query editor, one row per account and vendor:

```sql
UPDATE integration.qbo_account_map SET qbo_account_id = <ID> WHERE account_code = '5010';
UPDATE integration.qbo_vendor_map SET qbo_vendor_id = '<ID>' WHERE supplier_code = 'BWF';
```

Set go-live and send the month:

```bash
aws lambda invoke --function-name truemargin-qbo-sync --cli-binary-format raw-in-base64-out --payload '{"start": "2026-12-01", "by": "kamran", "through": "2026-12-30"}' out.json
cat out.json
```

Then in the query editor:

```sql
SELECT doc_number, total_minor, state, external_id FROM integration.outbox ORDER BY txn_date, seq;
SELECT o.doc_number, a.call, a.outcome FROM integration.sync_attempt a JOIN integration.outbox o ON o.id = a.outbox_id ORDER BY a.id;
```

What you should see:

| You try | What should happen |
| --- | --- |
| The first invoke | `written` lists 8 journals from `TM-20261202-01` to `TM-20261230-01`, `created` the same 8 |
| `TM-20261228-01` in the sandbox | Journal entry for 4,485.00 with the four lines above and Bluewater on the A/P line |
| The invoke again | `written` and `created` are empty |
| Before setting the secret | `"skipped": "QuickBooks is not connected yet"`, and the outbox still fills |
| Set the sandbox's closing date to Dec 31 before the first invoke | All 8 `held`, one exception each in the queue |
| Clear the closing date, then `{"release": "TM-20261228-01"}` | `created` lists `TM-20261228-01` |

[Image: qbo-journal.png - TM-20261228-01 in the sandbox company]

[Image: outbox.png - the outbox, all rows sent]

[Image: attempts.png - the attempt rows for one journal]

Cost: 24 short Lambda runs a day, a scheduler that's free at this volume, and one Secrets Manager secret ($0.40 a month). The QuickBooks API calls are free on a sandbox.

## Close

When QuickBooks doesn't answer, TrueMargin doesn't guess. It writes down that it doesn't know, asks on the next run, and sends again only with the same requestid.

Tomorrow: everything that goes to a person, the held journals included, lands in one queue. The exception queue is the product.

When an API call times out in your system, what does the retry assume?
