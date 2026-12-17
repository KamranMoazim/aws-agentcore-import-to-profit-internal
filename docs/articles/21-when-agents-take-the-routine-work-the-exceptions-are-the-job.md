# When Agents Take the Routine Work, the Exceptions Are the Job - an Exception Queue With Owners and SLAs on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 21, add yourself to a group, run the seed script, sign in to the inbox, try the rows in the "What you should see" table, and take the screenshots marked Image.]

Container SHP-1042 has four problems, and nobody owns any of them.

Foshan Lianyi billed 100 lamps and packed 95. That's $110 of goods Oakline will pay for and never receive. Both packing lists contradict themselves. The forwarder booked one 40HC for 293 packages and 48 CBM; the cartons add up to 292 packages and 57 CBM.

Days 2 and 3 found all of it. Each finding is a row next to a document. It is Friday, the 70% balance goes out on Monday, and the only person who would notice the lamps is whoever happens to open that invoice.

This is day 21 of TrueMargin, a 30-day build of an importer's back office on AWS. Days 21 to 25 hand the routine work to agents. Before any agent touches anything, the work they can't do needs a home: one queue, where every problem has an owner, a clock, and a definition of done.

## What an exception is

A check is a fact: "the invoice bills 5 more lamps than the packing list shows". An exception is a decision somebody owes: claim $110 from Foshan before the balance is paid, or accept the difference and say why.

Most of a back office runs itself. Invoices match, containers arrive, receipts agree. The part that needs a person is small, and it is where the money goes. A buyer who chases every invoice wastes the day. A buyer who sees only the five that don't match, sorted by what they cost, has a job they can finish.

So the queue has to answer four questions for every row:

| Question | Why it matters |
| --- | --- |
| Who owns it? | "The team" owns nothing. One role, named, can be asked on Monday. |
| How old is it? | In working hours. Friday 4 p.m. to Monday 9 a.m. is one hour, not 65. |
| When is it late? | Each kind has its own clock. A changed bank account can't wait two days. |
| What does closed mean? | "Done" without evidence is how a $110 shortfall gets paid. |

## The taxonomy

Every check from days 2 to 20 maps to one of 34 exception types, plus a catch-all. Each type names the day that raises it, its owner, a severity and an SLA in business hours:

| Stage | Examples | Owner | SLA |
| --- | --- | --- | ---: |
| Documents | unreadable scan, no matching PO, duplicate | buyer, AP clerk | 8 h |
| Terms | invoice vs PO, payment terms changed | buyer | 8-16 h |
| Fraud risk | supplier bank account changed | controller | 4 h |
| Packing | packing list contradicts itself, booking doesn't fit | ops | 16 h |
| Billing | billed is not what was packed | buyer | 8 h |
| Logistics | tracking failed, milestone overdue, demurrage, detention, shipment delayed | ops | 8 h |
| Landed cost | duty or freight off the estimate | controller, AP clerk | 16 h |
| Receiving | short, damaged, stock difference | ops | 8-24 h |
| Matching | billed but not received, over the order, price, currency, not on the PO | AP clerk | 8-16 h |
| Books | posting refused, sale not recorded, FX rate missing, sync unconfirmed | controller, AP clerk | 4-8 h |
| Margin | margin moved after a late cost | controller | 40 h |

Four roles do all of it: the buyer (talks to factories), ops (containers and the warehouse), the AP clerk (bills and payments) and the controller (the books, and anything past its SLA).

Two rules keep the queue small. Errors raise an exception; warnings stay on the document unless the type says a warning still needs someone. And one decision is one row: the booking is short one package and 9 CBM, which is two checks but one email to the forwarder.

## What "resolved" means

Each type says what done means, in a sentence, and which resolutions it accepts:

| Type | Resolved means | Allowed |
| --- | --- | --- |
| Billed is not what was packed | Claimed from the factory before the 70% balance is paid | debit note, reissued invoice, accepted variance |
| Supplier bank account changed | Called back on the number in our vendor master, never one in the email | verified by call-back, rejected as fraud |
| Invoice arithmetic | The factory reissues; we never pay a figure we corrected ourselves | reissued invoice |
| Booking doesn't fit | The forwarder confirmed a booking that matches, or a bigger box | booking updated, no action needed |

Each resolution needs its evidence. A debit note needs its reference, amount and currency. A call-back needs who confirmed it, when, and where the number came from. A money variance can't be closed as "no action needed".

## What I built

![TrueMargin day 21](../diagrams/day21-the-exception-queue.png)

```
Buyer, ops, AP clerk, controller
  -> Cognito                              one group per role, MFA required, no self sign-up
  -> CloudFront -> S3 (OAC)               the inbox page, strict CSP
  -> API Gateway HTTP API (JWT)           GET /exceptions, GET /exceptions/{id}, POST /exceptions/{id}/events
       Exceptions API Lambda              role from the token, one row lock per event
  -> Aurora                               ops.exception, ops.exception_event (append-only)
EventBridge, hourly in office hours
  -> Aging Lambda                         new checks become exceptions; age and breaches to CloudWatch
       CloudWatch alarm -> SNS            anything past SLA goes to the controller
```

New code:

- `truemargin/exceptions/taxonomy.py`: the 34 types, their owners, SLAs, resolutions and the checks that raise them.
- `truemargin/exceptions/aging.py`: business hours in New York, with the daylight-saving rule written out.
- `truemargin/exceptions/lifecycle.py`: statuses, who may do what, and what each action needs.
- `db/migrations/V014__exceptions.sql`, `db/exceptions_repo.py`: the queue, its history, and the sync from checks.
- Two Lambdas (`exceptions_api`, `exception_aging`), the `ExceptionInbox` construct, and a plain JavaScript inbox in `web/inbox`.

## How it works (follow the numbers)

1. A person signs in through the Cognito hosted page, with a one-time code from an authenticator app.
2. The browser loads the inbox from CloudFront.
3. CloudFront reads the page from a private S3 bucket. Nobody can read the bucket directly.
4. The page calls the API with the ID token, which carries the person's groups.
5. The HTTP API checks the token on every route before anything runs.
6. The Lambda reads the roles from the token, lists what those roles own, and turns each action into an event. The row is locked, the rules are checked, the event is appended, and the exception changes in one transaction.
7. Every weekday, from 13:00 to 22:00 UTC, EventBridge runs the aging Lambda once an hour.
8. It turns any new check into an exception. Running it twice raises nothing twice.
9. It publishes how many are open, how many are past SLA, and the oldest, overall and per owner.
10. An alarm on "past SLA above zero" sends the escalation to the controller.

## The key code

One function decides whether a check becomes an exception:

```python
def for_check(check_code: str, severity: str = "error") -> ExceptionType | None:
    if check_code in NOT_EXCEPTIONS:
        return None
    t = BY_SOURCE.get(check_code, BY_CODE["unclassified"])
    if severity != "error" and not t.warnings_too:
        return None
    return t
```

A check nobody mapped goes to `unclassified`, owned by ops, rather than disappearing. A test scans the repository for every check code and fails the build if one isn't mapped to exactly one type, so the next day's checks can't be forgotten.

Age is counted in business seconds, one working day at a time:

```python
while day <= last:
    if _is_workday(day):
        a = max(start, to_utc(datetime.combine(day, OPEN)))
        b = min(end, to_utc(datetime.combine(day, CLOSE)))
        if b > a:
            total += b - a
    day += timedelta(days=1)
```

The lamps were raised Wednesday at 10:00 New York time. On Friday at 11:00 the inbox says "2d 1h" (17 working hours, at 8 per day), and the 8-hour SLA ran out Thursday at 10:00. The row is red and the controller has been told.

The bank-change rule is one line, because it is the whole control:

```python
if t.code == "vendor_bank_change" and ev.resolution == "verified_by_callback":
    if ev.details.get("called_number_source") != "vendor_master":
        raise Refused("call back on the number in the vendor master, never one in the email")
```

The database holds the rest. A closed exception without a resolution fails a CHECK constraint, and the history refuses UPDATE, DELETE and TRUNCATE:

```sql
ALTER TABLE ops.exception ADD CONSTRAINT exception_closed_has_resolution
    CHECK ((status IN ('resolved', 'dismissed')) = (resolved_at IS NOT NULL AND resolution IS NOT NULL));
```

Agents can comment and propose, nothing else. Approving a proposal is not an inbox action at all; day 24 builds the approval step, and the person who prepared a change can't approve it.

## The gotcha: the groups claim is a string

Cognito puts a user's groups in the ID token as a list: `["buyer", "ops"]`. The obvious handler checks `"buyer" in claims["cognito:groups"]`, and a unit test that passes a list agrees.

The HTTP API's JWT authorizer doesn't pass the list through. It flattens array claims into a string, so the Lambda receives `"[buyer ops]"`. `"buyer" in "[buyer ops]"` is still `True`, which is why the obvious handler looks fine. `"ap" in "[ap_clerk]"` is also `True`. A substring check on a role is an authorization bug that only shows up for the wrong role name.

The fix parses both shapes and keeps only roles that exist:

```python
raw = claims.get("cognito:groups") or []
if isinstance(raw, str):
    raw = raw.strip("[]").replace(",", " ").split()
return tuple(r for r in raw if r in taxonomy.ROLES)
```

The API test sends the claim both ways.

## Testing it without AWS

992 tests now, 116 of them today:

- The day 2 and 3 checks of the running example raise exactly four exceptions, with the owners and titles above. Syncing again raises nothing.
- Day 4's four first-time supplier codes raise one exception each. When a person confirms the SKU, the next sync says so on the exception, and ops closes it with the SKU.
- Every type from day 2 to day 20 appears in the inbox with an owner and an age (the later days through planned stand-ins, see below).
- Business hours with Hypothesis: the hand-written New York offset agrees with Python's `zoneinfo` on 2,000 random instants, adding business time and then measuring it gives back the same number, and three consecutive spans add up.
- Every refusal: the wrong role, a missing note, a debit note without an amount, a bank change called back on the email's number, an agent trying to resolve.
- The database on its own: no closed row without a resolution, no edit to history.
- The infrastructure: MFA required, no self sign-up, the JWT authorizer on every route, the bucket private with TLS only, CORS only from the inbox, the alarm wired to SNS.

Days 4, 6, 7, 11, 12, 17, 18 and 19 merged while I was building this. The scan test refused to pass until day 4's new check codes had an owner. Days 6, 7, 11, 12, 17 and 19 write their own rows straight into the table, so the sync adopts them: it stamps a due time and writes the opening event. Days 6 and 7 name their owner 'logistics', a team nobody signs in as, so a trigger files those rows under ops and keeps the raised value in the evidence. Day 12 closes its own match exceptions when a recount finds the goods, so a second trigger records that as `cleared_by_rematch` and empties it again if the variance comes back. The other days from 5 to 20 aren't merged yet. To show every type now, `scripts/seed_exceptions.py` raises 14 stand-ins from `tests/fixtures/example/exceptions_planned.json`, each marked with the day that will raise it for real.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all -c alarm_email=you@example.com
POOL=$(aws cloudformation describe-stacks --stack-name TrueMarginApp --query "Stacks[0].Outputs[?ends_with(OutputKey,'UserPoolId')].OutputValue" --output text)
aws cognito-idp admin-create-user --user-pool-id $POOL --username you@example.com --user-attributes Name=email,Value=you@example.com Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --user-pool-id $POOL --username you@example.com --group-name buyer
export CLUSTER_ARN=$(aws rds describe-db-clusters --query "DBClusters[?starts_with(DBClusterIdentifier,'truemargindata')].DBClusterArn | [0]" --output text)
export SECRET_ARN=$(aws secretsmanager list-secrets --filters Key=description,Values="Generated by the CDK for stack: TrueMarginData" --query "SecretList[0].ARN" --output text)
export DB_NAME=truemargin
python3 scripts/seed_exceptions.py
```

Open the `InboxUrl` output, sign in with the temporary password from the email, and set up the authenticator.

What you should see:

| You try | What should happen |
| --- | --- |
| Sign in as a buyer | "Mine" lists the buyer's rows; PO-1042 "billed is not what was packed" is first, red, $110.00 |
| Switch to "Everyone's" | The four SHP-1042 exceptions, four supplier codes waiting for a SKU, and the 14 stand-ins, rows past their SLA first |
| Open the lamps | The checks that raised it, "Resolved means", and the history so far |
| Resolve with a debit note but no amount | 422, the resolution needs `amount_minor` |
| Resolve with the debit note's reference, 11000, USD and a note | Closed; the history shows who and when |
| Act on an ops row as a buyer | 403, that row belongs to ops |
| Call the API with no token | 401 from API Gateway, before the Lambda runs |
| Wait an hour in office hours | `TrueMargin/Exceptions` shows Open and Breached by owner |
| Breached above zero | The alarm email |

[Image: inbox.png - the buyer's inbox with the red PO-1042 row]

[Image: detail.png - the lamps exception with evidence and history]

[Image: refused.png - the debit note refused without an amount]

[Image: metrics.png - Open and Breached by owner in CloudWatch]

Cost: Cognito, the HTTP API, CloudFront and one Lambda all sit in their free tiers at this size. The schedule matters more than any of them. Aurora from day 1 pauses after 10 idle minutes. An aging run every 15 minutes around the clock would keep it awake two thirds of the time, about $29 a month at 0.5 ACU. Ten runs per weekday, while people are using it anyway, add almost nothing.

## Close

Agents will do most of the routine work from tomorrow. That only helps if what they can't do lands somewhere a person owns, with a clock that counts the hours people actually work, and a definition of done that a $110 shortfall can't slip through.

Tomorrow: the triage agent on AgentCore. It reads each new exception, gathers the documents and history, and proposes a resolution. It can't resolve anything; that stays with the owner.

What's the oldest exception in your team's queue, and who owns it?
