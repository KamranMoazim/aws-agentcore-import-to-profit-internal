# 0018: ECB reference rates from Frankfurter, booked at the invoice date, revalued at month end, realized at the bank's rate

Status: accepted, day 18

## Context

Brightway (DGBW) invoices PO-1043 in yuan: CNY 44,300.00, 30% deposit (CNY 13,290.00, paid Sep 8 and on the books at $1,865.26 since day 17) and a balance of CNY 31,010.00 due on payment. TrueMargin's books are in dollars (ASC 830: USD is the functional currency, CNY a foreign currency). Three questions follow:

- **At what rate is the payable booked?** The invoice is dated Saturday Oct 24, 2026. Day 17 carried a hard-coded rate on the event.
- **What is it worth at a month end while it's still owed?** The yuan owed don't change; their dollar value does.
- **What did it cost when paid?** On Dec 8 the bank charged $4,364.53 for CNY 31,010.00, at its own rate (7.1050), not the reference rate.

## Options

For rates:

1. **The bank's rate for everything.** Only known when a payment is made; nothing to book the invoice or revalue with.
2. **A paid FX data API** (Open Exchange Rates, XE, Wise). A key, a contract and a secret for a few rates a month.
3. **The ECB reference rates through Frankfurter** (api.frankfurter.dev, v2): free, no key, open source, one call for a date range, and a provider field that says which central bank published each value. The ECB publishes around 16:00 CET on TARGET working days, and quotes CNY against EUR; Frankfurter rebases to USD (base=USD), so the USD/CNY value is a cross rate.

For the month end:

1. **Revalue and reverse on day 1** of the next month. A classic manual-journal pattern; it doubles the entries and, if the reversal fails, the payable is stated twice.
2. **Revalue without reversing.** Each month adjusts from what the books carry to what the yuan are worth now. 2010's dollar balance is always the last revalued value, and the payment realizes the rest.

## Decision

Rates option 3, month-end option 2.

- **`integrations/frankfurter/client.py`** calls `GET /v2/rates?from=&to=&base=USD&quotes=CNY&providers=ECB&expand=providers`. It reads the ECB provider's own `date` (a Saturday request answers with Friday's value, and the client keeps Friday's date), skips the identity record (USD to USD), drops observations outside the range, parses rates as `Decimal`, and refuses two different values for one ECB day. A 429 or 5xx is an error, never an empty list.
- **`master.fx_rate`** (V010) keeps `(provider, base, quote, rate_date, rate)`, insert-only: a trigger refuses UPDATE and DELETE. If Frankfurter later publishes a different value for a stored day, `fx_repo.store` reports a conflict and keeps the first one, because an entry may already be booked at it.
- **Booking**: the Loaded On Board event carries the invoice date as `rate_date`. The posting rule books the yuan balance at the last ECB rate on or before that date, at most 7 days old (`RATE_MAX_AGE_DAYS`). If the rate isn't stored yet, the event is `NotReady` and goes back to the queue, like any other event that waits. A `rate` on the event overrides it, for a contracted rate. Oct 24 uses Oct 23's 7.1600: CNY 31,010.00 = $4,331.01.
- **Revaluation**: `truemargin.fx.revaluation` posts one entry per revalued account and month end, key `fx:reval:<account>:<YYYY-MM>`. Per PO, the line on 2010 carries **CNY 0.00** and the dollar difference, against 7010 (unrealized FX). Oct 31 at 7.1220: +$23.10. Nov 30 at 7.1490: -$16.44. Only accounts flagged `revalue` are touched: the yuan deposit (1210) is a prepayment settled in goods and stays at cost.
- **CNY 0.00 lines**: V010 replaces the amount check with `amount_minor > 0 OR (amount_minor = 0 AND currency <> 'USD')`. Every line still needs a positive dollar amount, and `ledger.validate` allows a zero amount only on a revalued account.
- **Payment**: Balance Paid in yuan carries `usd_paid`, what the bank debited. The payable comes off at its carrying value (all of it when the whole balance is paid, pro rata half-even for a part payment), cash at `usd_paid`, and the difference goes to 7000 (realized FX): $4,364.53 - $4,337.67 = $26.86 loss.
- **FX is not inventory cost.** Goods in transit for PO-1043 stay at $6,196.27 (deposit at cost plus the balance at the booking rate). The $33.52 total FX (23.10 - 16.44 + 26.86 = 4,364.53 - 4,331.01) is a P&L line, as ASC 830 requires for a foreign-currency payable.
- **Schedules** (EventBridge Scheduler, each with its own role that can invoke one Lambda): `truemargin-fx-rates` weekdays at 17:00 UTC, fetching the last 7 days so a missed run fills itself in; `truemargin-fx-revalue` on the 1st at 06:00 New York time, for the month that just ended. Both retry twice within two hours.

## Consequences

- The cost of a yuan purchase reads as a booked amount plus a separate FX line, and the controller can see how much of it was the rate and how much the bank's spread: $7.97 on Dec 8 (the bank's $4,364.53 against $4,356.56 at the ECB's 7.1180).
- An event dated after a month end that is revalued already (a late invoice for October) would change what October should have revalued. Day 20 closes periods so nothing posts into a closed month; until then, a rerun of the revaluation for a later month adjusts from the books as they are.
- The ECB reference rate is a cross rate through EUR and published once a day. It is the reference, not a dealing rate; the bank's rate is only used where money moved.
- The Frankfurter recordings in `tests/fixtures/frankfurter/` were built from the v2 OpenAPI schema, not recorded live: this build environment can't reach api.frankfurter.dev. Their rates are illustrative stand-ins. `make live-frankfurter` (or `FRANKFURTER_LIVE=1 pytest -m slow`) runs the client against the real API, and `scripts/live_frankfurter.py --record` replaces the fixtures with real exchanges.
- Nothing was deployed. `cdk synth` (through the infra tests) and the day 16 to 18 tests pass; pgvector-only tests from day 4 were not run locally.
