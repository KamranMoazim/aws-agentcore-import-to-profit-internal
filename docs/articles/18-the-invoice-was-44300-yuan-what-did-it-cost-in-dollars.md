# The Invoice Was 44,300 Yuan. What Did It Cost in Dollars? - ECB Rates, Month-End Revaluation and Realized FX on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 18, backfill the rates, put the events, run both revaluations, check the "What you should see" table, and take the screenshots marked Image. The rates in this article are stand-ins until the backfill runs against the real ECB rates.]

Dongguan Brightway's invoice for PO-1043 says CNY 44,300.00. Oakline paid the 30% deposit in September and the balance in December. Ask what the linen throws cost in dollars and you can get four answers, depending on which day's rate you pick.

The deposit cost $1,865.26 on Sep 8. The balance was $4,331.01 on the invoice date, $4,354.11 at the end of October, $4,337.67 at the end of November, and $4,364.53 on the day the bank paid it.

All four are right. They answer different questions, and the books need each one in its place.

This is day 18 of TrueMargin, a 30-day build of an importer's back office on AWS. Day 17 posted every event in the container's life. One of them, paying the supplier in yuan, was refused with "day 18". Today it posts.

## Three moments for one payable

Oakline keeps its books in dollars (in US GAAP, ASC 830 calls that the functional currency). A payable in yuan is a foreign-currency item, and it is measured three times:

| Moment | Rate | Where the difference goes |
| --- | --- | --- |
| Booked, on the invoice date | The reference rate that day | Nowhere yet: this is the cost |
| Each month end, while still owed | The reference rate that day | 7010 Unrealized FX, on the P&L |
| Paid | What the bank actually charged | 7000 Realized FX, on the P&L |

Two ideas carry it:

- **The yuan owed don't change, their dollar value does.** Brightway is owed CNY 31,010.00 from October to December. What changes is how many dollars that is. A month-end revaluation moves the dollars and leaves the yuan alone.
- **FX is not the cost of the goods.** The throws went into inventory at the booking rate. If the yuan get dearer before Oakline pays, that's a currency loss, not more expensive throws. It goes on its own line in the P&L.

A deposit is different. CNY 13,290.00 paid in September is settled in goods, not cash, so it is not revalued. It stays at what it cost.

## The running example

PO-1043's balance through the three moments:

| Date | Rate (CNY per USD) | CNY 31,010.00 is | Entry |
| --- | ---: | ---: | --- |
| Sat Oct 24, invoice date | 7.1600 (ECB, Fri Oct 23) | $4,331.01 | Loaded On Board: Cr 2010 4,331.01 |
| Oct 31, month end | 7.1220 (ECB, Fri Oct 30) | $4,354.11 | Dr 7010 23.10, Cr 2010 23.10 (CNY 0.00) |
| Nov 30, month end | 7.1490 (ECB) | $4,337.67 | Dr 2010 16.44 (CNY 0.00), Cr 7010 16.44 |
| Dec 8, paid | 7.1050 (the bank's) | $4,364.53 | Dr 2010 4,337.67, Dr 7000 26.86, Cr 1000 4,364.53 |

Add the FX lines: 23.10 - 16.44 + 26.86 = $33.52. That is exactly $4,364.53 paid minus $4,331.01 booked. Unrealized plus realized always comes to that, whatever the rates did in between. A Hypothesis test checks it for random rates and amounts.

Two things the table doesn't show:

- **The bank's spread.** The ECB rate on Dec 8 was 7.1180, which makes CNY 31,010.00 worth $4,356.56. The bank charged $4,364.53. The $7.97 between them is what the conversion cost, inside the $26.86.
- **Inventory doesn't move.** PO-1043's goods went into transit at $6,196.27 (the deposit at $1,865.26 plus the balance at $4,331.01) and stayed there. The $33.52 is on the P&L.

The rates here are illustrative. The rates job fetches the real ones on deploy.

## Where the rates come from

The European Central Bank publishes reference rates for about 30 currencies every working day around 16:00 CET. They're free, they're the rates auditors and tax authorities recognize, and they're a reference: nobody deals at them.

[Frankfurter](https://frankfurter.dev) serves them as JSON, with no key. Its v2 API takes a date range and a base, and with `expand=providers` it says which central bank published each value, and on which day:

```bash
curl "https://api.frankfurter.dev/v2/rates?from=2026-10-19&to=2026-10-24&base=USD&quotes=CNY&providers=ECB&expand=providers"
```

The ECB quotes everything against the euro. Asking for base USD gets a cross rate, yuan per dollar through the euro, which is the direction the ledger converts in: CNY 31,010.00 / 7.16 = $4,331.01, rounded half-even once.

## What I built

![TrueMargin day 18](../diagrams/day18-the-invoice-in-yuan-in-dollars.png)

- **`integrations/frankfurter/client.py`**: one GET for a date range, rates as `Decimal`, the ECB's own publication date for each value.
- **Migration V010**: `master.fx_rate`, insert-only, and a ledger check that allows a CNY 0.00 line.
- **`truemargin/fx.py`**: the month-end revaluation and the share of the booked dollars a payment carries off.
- **Two Lambdas on EventBridge Scheduler**: `truemargin-fx-rates` on weekdays at 17:00 UTC, `truemargin-fx-revalue` on the 1st at 06:00 New York time.
- **Posting changes**: the loading books the yuan balance at the rate on the invoice date, and a yuan payment posts realized FX.

## How it works (follow the numbers)

1. On weekdays at 17:00 UTC, after the ECB publishes, the scheduler invokes the rates Lambda.
2. It asks Frankfurter for the last 7 days of USD/CNY, so a missed day fills itself in.
3. Each day's rate is stored once. A rerun stores nothing new.
4. A business event arrives: a container loaded, a balance paid.
5. The posting books the yuan balance at the rate in force on the invoice date, and a payment at what the bank charged. If the invoice date's rate isn't stored yet, the event waits in the queue, like any event that waits for another.
6. On the 1st, the scheduler invokes the revaluation for the month that just ended.
7. It reads what is still owed in yuan per PO, and posts the dollar difference against 7010.
8. The controller reads the trial balance.

## The key code

### A Saturday invoice gets Friday's rate

The ECB doesn't publish on weekends or TARGET holidays. Frankfurter answers a Saturday with Friday's value, and the provider record says so. The client keeps the ECB's date, not the date asked for, and drops the duplicates:

```python
for rec in data:
    if rec.get("base") != base or rec.get("quote") != quote:
        continue
    observed, value = _observation(rec)
    if not (start <= observed <= end) or value <= 0:
        continue
    prev = out.get(observed)
    if prev is not None and prev.rate != value:
        raise FrankfurterError(f"two different {base}/{quote} rates for {observed}: {prev.rate}, {value}")
    out[observed] = Rate(observed, base, quote, value)
```

The posting then looks up the last rate on or before the invoice date, at most a week old. Oct 24 gets Oct 23's 7.1600.

### A published rate is a fact

Once an entry is booked at a rate, that rate can't change under it. The table refuses updates and deletes:

```sql
CREATE TRIGGER fx_rate_insert_only BEFORE UPDATE OR DELETE ON master.fx_rate
    FOR EACH ROW EXECUTE FUNCTION master.refuse_rate_change();
```

If Frankfurter ever serves a different value for a day already stored, the job inserts nothing and logs a conflict for a person to look at.

### Paying off what the books carry

The payment doesn't care what the rate was on the invoice date. It takes the payable off at whatever the books carry now, after every revaluation, and the rest is realized:

```python
paid = _money(d, "usd_paid", FUNCTIONAL)
carried = fx.carrying_share(facts.balance(payable, po_number=d["po_number"]), owed, amount)
return {"payable": _usd_line(amount, carried), "cash": _usd_line(paid, paid),
        "fx": _usd_line(paid - carried, paid - carried)}
```

For a part payment, `carrying_share` takes the same share of the dollars as of the yuan, rounded half-even. The last payment takes whatever is left, so no cent stays on 2010 after the yuan reach zero.

The revaluation isn't reversed on the 1st. Each month adjusts from what the books carry to what the yuan are worth now, so 2010's dollar balance is always the latest value, and there's no second entry that can fail halfway.

## The gotcha: a line for zero yuan

The revaluation moves dollars and not yuan, so its line on 2010 says CNY 0.00 and $23.10. Day 16's ledger refused it. Every line had to be positive in both currencies, in Python and in a Postgres check, and that rule had caught real bugs.

I didn't want to loosen it for everything. A zero line on a dollar account, or a zero line with zero dollars, is still a mistake. So the rule became narrow, in both places:

```python
if ln.amount.minor == 0 and acct.revalue and ln.usd.minor > 0:
    pass
elif ln.amount.minor <= 0 or ln.usd.minor <= 0:
    raise Invalid(f"line {i}: amounts are positive; the side says which way it goes")
```

```sql
CHECK (amount_minor > 0 OR (amount_minor = 0 AND currency <> 'USD'))
```

The Python rule is the strict one: only an account flagged for revaluation, only with dollars. The database rule is the backstop. A test posts a zero-dollar USD line straight to Postgres and gets the check violation.

## Testing it without AWS

Frankfurter isn't reachable from where I built this, so its recordings are built from the v2 API schema, and the rates in them are stand-ins. `make live-frankfurter` runs the client against the real API, and `scripts/live_frankfurter.py --record` saves real exchanges in the same format to replace them.

The contract tests replay those recordings through the client: the exact query, the weekend carry-forward, the identity record skipped, a 429 as an error, and two values for one day refused.

The database tests run against Postgres 16 with the same migrations:

- rates stored once, a changed value reported and not written, update and delete refused
- the balance booked at $4,331.01 from Oct 23's rate
- Oct 31 revalues to $4,354.11 and Nov 30 to $4,337.67; rerunning October is a replay
- the Dec 8 payment leaves 2010 at zero in both currencies, $26.86 on 7000, and inventory still at $30,133.45
- both Lambdas, including the revaluation fetching a missing rate itself

The unit tests cover the revaluation lines, gains and losses, part payments, and the Hypothesis check that unrealized plus realized is paid minus booked. The whole suite has 672 tests.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
aws lambda invoke --function-name truemargin-fx-rates --cli-binary-format raw-in-base64-out --payload '{"from": "2026-09-01", "to": "2026-12-17"}' rates.json
cat rates.json
aws events put-events --entries file://tests/fixtures/ledger/put_events_shp_1042.json
aws lambda invoke --function-name truemargin-fx-revalue --cli-binary-format raw-in-base64-out --payload '{"month_end": "2026-10-31"}' oct.json
aws lambda invoke --function-name truemargin-fx-revalue --cli-binary-format raw-in-base64-out --payload '{"month_end": "2026-11-30"}' nov.json
aws events put-events --entries file://tests/fixtures/ledger/put_events_brightway_payment.json
awscurl --service execute-api "$API_URL/trial-balance?as_of=2026-12-31"
```

Run the revaluations after the events have posted (give `put-events` a few minutes). With real ECB rates the dollar amounts will differ from the article's; the shape won't.

What you should see:

| You try | What should happen |
| --- | --- |
| The rates backfill | `inserted` about 78, one per ECB working day, `conflicts: []` |
| The same backfill again | `inserted: 0`, the same number `already` |
| `master.fx_rate` for 2026-10-24 | No row: Saturday. The posting used 2026-10-23 |
| `oct.json` | Account `2010`, the Oct 30 rate, an `entry_id`, `replayed: false` |
| The October revaluation again | The same `entry_id`, `replayed: true` |
| `GET /trial-balance?as_of=2026-11-30` | 2010 is CNY 31,010.00 at the Nov 30 rate; 7010 is the net of two months |
| `GET /trial-balance?as_of=2026-12-31` | `balanced: true`; 2010 `0.00`; 7000 is the payment's realized FX; 1310 still `30133.45` |
| `UPDATE master.fx_rate SET rate = 7` in the query editor | Refused: "keeps published rates" |

[Image: rates-backfill.png - rates.json after the backfill]

[Image: trial-balance-nov.png - the trial balance at Nov 30 with 2010 and 7010]

[Image: trial-balance-dec.png - the trial balance at Dec 31 with 7000 and 2010 at zero]

Cost: two Lambdas that run for a second or two, about 23 times a month, and two schedules (EventBridge Scheduler is free for the first 14 million invocations a month). Frankfurter is free. Under a cent a month.

## Close

The invoice was 44,300 yuan. The throws cost $6,196.27 in dollars, the day title passed. Paying for them cost $33.52 more, and that's on its own line, where someone can see it.

Tomorrow: the first tables, lamps and throws sold before Bluewater's freight bill arrived. The margin reported that day was wrong by a share of $285.00. Day 19 fixes the past without rewriting it.

When you pay suppliers in their currency, do you book the invoice at the bank's rate or a reference rate?
