# Duty Is Per Line, and the Date Matters: HTS Rates, Section 301 and the Broker's 7501 on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 8, run the HTS sync once against the real USITC API (`USITC_LIVE=1 pytest tests/contract/test_usitc.py`), check the rates it stores against the HTS on the day you post, drop a real or redacted 7501 into the inbox, check the "What you should see" table, and take the screenshots marked Image. The rates in this article are illustrative and dated; check them before relying on any of them.]

SHP-1042 is on the water. In a few weeks a customs broker will file an entry for it, and Oakline Home Co. will owe US Customs a sum of money that nobody has written down yet.

Most small importers find out that number when the broker's invoice arrives. Then they find out it's not what they guessed, because they guessed it as one percentage of the container.

It isn't one percentage. The oak side tables on that box pay 25%. The lamps pay 28.9%. The linen throws pay 15%. And every one of those numbers depends on the day the goods are entered, not the day they were ordered or loaded.

This is day 8 of TrueMargin, a 30-day build of an importer's back office on AWS. Today: rates kept by date, an estimate per HTS line made the day the container is loaded, the broker's entry summary (CBP Form 7501) read by Bedrock Data Automation, and the two compared line by line. Every difference goes to a person.

## How US duty is worked out

Four things decide what a line of goods pays.

- **The HTS number.** The Harmonized Tariff Schedule of the United States classifies every product. The first six digits are the international HS code your factory puts on its invoice. The US adds two more for the tariff line and two for statistics. Oak side tables are 9403.60.8081: "other wooden furniture", then a statistical suffix.
- **The column 1 General rate** printed for that line. Many lines are "Free". The lamps' line is 3.9%. Some rates are specific ("2.8¢/kg") or compound ("2.8¢/kg + 5%"), which need a quantity in the HTS unit.
- **Additional duties in chapter 99.** These stack on top for some countries of origin. Section 301 on goods of China is the big one: list 3 (9903.88.03) is 25% and covers the furniture and lamp headings; list 4A (9903.88.15) is 7.5% and covers the throws. On the 7501, each one is its own row with its own duty.
- **The entered value.** Usually the price paid, converted to dollars and reported in whole dollars. Duty is the rate times that value, per row.

Then two fees on the whole entry:

- **MPF**, the Merchandise Processing Fee: 0.3464% of the entered value, with a floor and a cap that CBP resets every October 1. For fiscal year 2027 (from Oct 1, 2026) that's $34.58 and $670.86.
- **HMF**, the Harbor Maintenance Fee: 0.125% of the value of goods unloaded at a US seaport. No floor, no cap.

Duty, MPF and HMF are paid together on the 7501, usually within 10 working days of entry, through the broker and backed by the importer's customs bond.

## Why the date matters

19 CFR 141.69 says the rate is the one in force when the goods are entered. Most years that rule is a footnote. The last two weren't most years:

- **Section 301** on China, in force since 2018 and 2019, is still there.
- **The IEEPA tariffs** of 2025 were struck down by the Supreme Court on Feb 20, 2026.
- **A 10% surcharge under Section 122** ran from Feb 24 to Jul 24, 2026. A container that sailed in July and entered in August missed it. One that entered on Jul 24 didn't.
- **De minimis is gone.** The $800 duty-free allowance ended for Chinese goods on May 2, 2025, was suspended for everyone on Aug 29, 2025, stayed suspended after the IEEPA ruling, and is repealed by statute from Jul 1, 2027. For an importer that also ships small parcels direct from a factory, every parcel is now an entry.

So a rate isn't a number. It's a number between two dates. The estimate is made at departure for the expected entry date, and if something changes in between, the estimate is wrong for a reason nobody in the company did anything about. The system should say so before anyone asks.

## The running example

SHP-1042 sailed from Yantian for Newark, ETA Nov 28 when the estimate was made. Three kinds of goods, four PO lines:

| PO line | Goods | HTS | Value | Rates | Duty |
| --- | --- | --- | --- | --- | --- |
| PO-1042 / 1 | 240 oak side tables | 9403.60.8081 | $11,640 | Free + 25% | $2,910.00 |
| PO-1042 / 2 | 100 ceramic lamps | 9405.21.6000 | $2,200 | 3.9% + 25% | $635.80 |
| PO-1043 / 1 | 400 small linen throws | 6301.90.0030 | $3,799 | 7.5% + 7.5% | $569.86 |
| PO-1043 / 2 | 200 large linen throws | 6301.90.0030 | $2,388 | 7.5% + 7.5% | $358.20 |

PO-1043 is the 44,300-yuan invoice from day 18, converted at the ECB rate of 7.16. The entered value is $20,027. MPF is $69.37, HMF $25.03, and the estimate comes to **$4,568.26**.

A blended guess ("duty is about 20% on furniture from China") would have put the duty at $4,005. The lines add up to $4,473.86, so the guess is $468 short, on one container.

## What I built

[Image: docs/diagrams/day08-duty-is-per-line-and-the-date-matters.png]

1. **Rates by date** (`truemargin/duty/rates.py`), pure Python: an HTS line's General rate and each chapter 99 action, each with `effective_from` and `effective_to`. A lookup always takes a day.
2. **Fees** (`truemargin/duty/fees.py`): MPF with its floor and cap by fiscal year, HMF.
3. **The estimator** (`truemargin/duty/estimate.py`): per line, problems listed instead of guessed.
4. **A USITC client** (`integrations/usitc/`): the public HTS REST API, with the rate carried down to the 10-digit line.
5. **The 7501 reader** (`truemargin/duty/entry_summary.py`) and a third BDA blueprint (`truemargin/blueprints/entry_summary.json`).
6. **The comparison** (`truemargin/duty/compare.py`): what differs, on which HTS number, and why.
7. **A migration** (`V018__duty.sql`): classification history, `master.hts_rate`, `master.tariff_action`, `logistics.duty_estimate` and `logistics.entry_summary`.
8. **Three Lambdas and three routes**: the departure estimate (from EventBridge), the weekly HTS sync (EventBridge Scheduler), and `PUT /skus/{sku}/hts`, `POST /shipments/{ref}/duty-estimates`, `GET /shipments/{ref}/duty` behind IAM.

## How it works (follow the numbers)

1. Day 6's tracking puts `ContainerLoaded` on the default bus when the box is on the ship.
2. A rule sends it to the duty-estimate Lambda.
3. The Lambda works out the expected entry date (the latest ETA, else sailing plus 35 days), prices each line on that date and stores the estimate.
4. Once a week, EventBridge Scheduler runs the HTS sync, which asks USITC for each heading our SKUs use.
5. A changed rate closes the old row the day before and opens a new one. Nothing is edited in place.
6. The broker emails the 7501. Day 2's document pipeline reads it with the new blueprint.
7. The normalizer checks the form's arithmetic, compares it with the estimate and raises each difference as an exception for the controller.
8. When the form adds up, it puts `Entry Summary Filed` on the bus. Day 17 books the duty that's owed from it.
9. A person classifies SKUs and reads the estimate against the 7501 through the API.

## The key code

### A rate is a number between two dates

```python
@dataclass(frozen=True)
class TariffAction:
    heading: str                     # 9903.88.03
    name: str                        # "Section 301, list 3"
    rate: str                        # "25%"
    countries: tuple[str, ...]
    covers: tuple[str, ...]          # HTS prefixes, any length
    effective_from: date
    effective_to: date | None = None
    excludes: tuple[str, ...] = ()

    def applies(self, htsno, country, on):
        return (country in self.countries
                and self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)
                and any(htsno.startswith(p) for p in self.covers)
                and not any(htsno.startswith(p) for p in self.excludes))
```

`RateBook.applied(htsno, country, on)` returns the HTS line's own rate, then every action that applies. Two General rates in force on the same day for one number is an error, not a choice. In the database, a revised rate is an `UPDATE ... SET effective_to` on the old row and an `INSERT` of the new one, so you can always ask what the rate was on the day a past entry was filed.

The estimate also asks which days between departure and entry change anything for a line. If Section 122 had still been running, an estimate made on Jul 10 for an Aug 2 entry would have said "9403.60.8081 changes on Jul 25" next to a number that included the 10%.

### Only percentages are computed

```python
def ad_valorem(text: str) -> Decimal:
    t = (text or "").strip()
    if t.lower() == "free":
        return Decimal(0)
    m = _PCT.match(t)
    if not m:
        raise NotAdValorem(f"rate {text!r} is not ad valorem")
    return Decimal(m.group(1))
```

A specific or compound rate needs the quantity in the HTS unit (kilograms, dozens, pairs), and a purchase order line rarely carries it in the right unit. Rather than guess, the line becomes a problem on the estimate: `not_ad_valorem`, along with `not_classified`, `no_rate` and `no_fx_rate`. An estimate with problems is stored and shown, but marked incomplete. That's more useful than a confident wrong number.

### MPF has a floor, a cap and a year

```python
def mpf(entered_value: Money, entry_date: date) -> Money:
    y = mpf_year(entry_date)
    raw = percent_of(entered_value, y.percent)
    return max(y.minimum, min(raw, y.maximum))
```

`mpf_year` looks up the fiscal year (October to September) in a table, and a year that isn't there raises `UnknownFeeYear` instead of reusing last year's numbers. So on Oct 1 the estimate stops until someone updates the table from CBP's notice. That's on purpose: a fee that quietly uses the old cap is the kind of error nobody finds.

### The 10-digit line usually prints no rate

The USITC API returns the schedule as a flat list with an `indent` on each article. The statistical line 9403.60.8081 shows its description and its units, and an empty `general`. Its rate is printed on the 8-digit line above it.

```python
def lines(articles):
    stack, out = [], []
    for a in articles:
        while stack and stack[-1].indent >= a.indent:
            stack.pop()
        stack.append(a)
        if len(a.digits) != 10:
            continue
        rated = next((s for s in reversed(stack) if s.general and s.htsno), None)
        ...
```

A stack of ancestors gives each line its full description and the nearest rate above it. The Section 301 duties don't appear as rates at all, only as footnotes ("See 9903.88.03"). I keep those references for a person to see and take the action rates from `master.tariff_action`, never from parsing footnotes.

### The 7501 checks its own arithmetic

A line of goods with a Section 301 duty takes two rows on the 7501: the chapter 99 number with its rate and duty, then the HTS number with the entered value and its own rate and duty. Both carry the same line number. The reader groups them back, then checks before anything is compared:

- every rate times the line's entered value is the duty shown, to the cent;
- the line duties add up to block 37, MPF plus HMF to block 39, and 37 plus 39 to block 40;
- the entered values add up to the total;
- each line has exactly one goods number.

A form that fails is stored with its checks for a person, and nothing is announced. Dates are read as MM/DD/YYYY here, because that's the form's own convention. A factory invoice dated 03/10/2026 is still refused as ambiguous.

### Then the 7501 is compared with the estimate

```python
for n in sorted(est.keys() & act.keys()):
    e, a = est[n], act[n]
    if e.rates != a.rates:
        ...  # "rates": an action started or ended, an exclusion
    elif e.value != a.value:
        ...  # "value": usually the broker's exchange rate
for n in sorted(act.keys() - est.keys()):
    ...      # "classification": the broker used a number we didn't estimate
```

Each difference is named by its cause, so the controller can see what happened without redoing the sum. And each one becomes an exception in `ops.exception`, keyed by entry number, HTS number and kind, so a 7501 that's read twice raises it once.

For SHP-1042 the broker's entry came back at **$4,569.34**, $1.08 more than the estimate:

- **value** on 6301.90.0030: the broker converted 44,300 yuan at CBP's certified rate (7.1520) instead of the ECB's 7.16, so $6,194 instead of $6,187, and $1.04 more duty;
- **mpf**: $69.40 against $69.37;
- **hmf**: $25.04 against $25.03.

Three exceptions for $1.08. That sounds like noise, and PLAN.md says to raise it anyway: duty is a compliance matter, and the system doesn't decide which differences are fine. A controller who sees the same "certified rate" difference every month can decide to estimate with CBP's rates instead. That's their decision to make with the numbers in front of them.

The 7501 is still what's owed, so it's still what gets booked. `Entry Summary Filed` goes out when the form adds up, whatever the comparison says.

## The gotcha: the broker doesn't price your PO lines

My first comparison paired estimate lines with 7501 lines one to one. It failed on the first real-looking form.

The estimate prices each PO line, because that's where the values and SKUs are: two lines of throws, $3,799 and $2,388. The broker enters each HTS number once per invoice: one line of throws, $6,194. And the broker computes 7.5% on the total, while the estimate rounded each PO line to the cent. Same rates, same value, and the duty can still differ by a cent.

So both sides are now grouped by HTS number before they're compared. When the rates and the total value agree, the 7501's duty is recomputed on its own total; if that matches what the form shows, the cents are rounding and aren't raised. They still show in the total difference.

The other gotcha is smaller: the ECB rate and CBP's certified rate will almost never agree, so a yuan line will show a value difference on every entry. The ADR says why I left it that way for now.

## Testing it without AWS

```bash
pip install -r requirements-dev.txt
pytest
```

- **Unit tests**: rates by date, a rate that ends and one that starts, Section 301 by country and prefix, an exclusion, Section 122 inside and outside its window, MPF at the floor, the cap and an unknown year, HMF, SHP-1042's estimate to the cent, every problem kind, the 7501 reader and each of its arithmetic checks, the comparison with every kind of difference, the rounding case, and the USITC parser carrying rates down the indent.
- **Database tests** on a local Postgres: classification history, the rate sync closing and opening rows, one departure estimate per shipment, the entry date from the ETA and from sailing plus 35 days, the 7501 saved through day 2's normalizer, three exceptions raised once however often it's read, a 7501 that doesn't add up and isn't announced, one for no known shipment and one with no estimate, and the API refusing a classification without a signed caller.
- **Infrastructure tests**: the three Lambdas, the rule on `ContainerLoaded`, the weekly schedule, the third blueprint, and who may put `Entry Summary Filed`.

`hts.usitc.gov` wasn't reachable from where I built this, so the USITC fixtures in `tests/fixtures/usitc/` are written by `scripts/make_usitc_fixtures.py` to the documented export shape. There's a live contract test that calls the real API; it's skipped unless `USITC_LIVE=1`, and I haven't run it yet. The 7501 is made up too (`scripts/make_entry_summary_fixtures.py`), with a made-up filer code and importer number.

1,453 tests pass, and the 3 live API tests (2 of them today's) are skipped. `cdk synth` passes.

## Deploy and see it working

```bash
npx cdk deploy --all
aws lambda invoke --function-name truemargin-hts-sync out.json
awscurl --service execute-api -X PUT "$API_URL/skus/OAK-ST-01/hts" \
  -d '{"htsno":"9403.60.8081","basis":"broker advice"}'
awscurl --service execute-api -X POST "$API_URL/shipments/SHP-1042/duty-estimates"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/duty"
```

The action rates (Section 301 and the like) are loaded from `master.tariff_action`, not from USITC. Check them against the current chapter 99 before the first estimate.

What you should see:

| You try | What should happen |
| --- | --- |
| The HTS sync | One rate per 10-digit number your SKUs use, `added` on the first run, `unchanged` on the second |
| `PUT /skus/{sku}/hts` without SigV4 | 403 |
| `PUT /skus/{sku}/hts` with a 6-digit code | 400 |
| `ContainerLoaded` for a shipment | One estimate with `reason: departure`; a second event makes none |
| A SKU with no HTS number | The estimate stored as incomplete, with a `not_classified` problem |
| A 7501 PDF in the inbox | `GET .../duty` shows the estimate, the entry and each difference |
| A 7501 whose lines don't add up to block 37 | Stored as `needs_review`; no `Entry Summary Filed` |
| The same 7501 again | No new exceptions |

[Image: duty-view.png - the GET /shipments/SHP-1042/duty response with the three differences]

Cost: the sync is a handful of HTTP calls a week. The estimate is a few database reads per container. The 7501 is one BDA page per entry.

## Close

Duty isn't a percentage of the container. It's a rate per HTS line, plus whatever chapter 99 adds for that country, on the day of entry, plus two fees on the whole entry. Get any of those wrong and the landed cost of every unit is wrong with it.

SHP-1042 was estimated at $4,568.26 the day it was loaded. The broker's entry says $4,569.34. The $1.08 is three exceptions for the controller, and the 7501 is what gets booked.

Tomorrow: freight. The forwarder's invoice, demurrage and detention, and the costs that turn up after the goods have already been sold.

How do you estimate duty before the broker's entry arrives: per line, or as one percentage of the container?
