# 0008: Duty per HTS line, rates kept by date, and the broker's 7501 checked against the estimate

Status: accepted, day 8

## Context

SHP-1042 holds three kinds of goods: oak side tables (PO-1042), ceramic lamps (PO-1042) and linen throws (PO-1043, priced in yuan). Each has its own HTS number, its own column 1 General rate and its own additional duties. Duty is assessed at the rates in force on the **date of entry**, not the order date or the sailing date, and those rates moved several times in 2025 and 2026: Section 301 on goods of China stands; the IEEPA tariffs were struck down by the Supreme Court on 2026-02-20; a 10% Section 122 surcharge ran from 2026-02-24 to 2026-07-24.

Three numbers matter to the business:

1. **The estimate at departure,** accrued with estimated freight (day 17's `Costs Accrued`) and carried into the landed cost (day 10) until the real figure arrives.
2. **The broker's entry summary** (CBP Form 7501), which is what is owed.
3. **The difference,** which PLAN.md makes a compliance matter: never resolved by the system alone; the controller decides.

## Options

1. **One blended rate per container** (duty as a percent of the invoice). Simple, wrong for every line: the side tables pay 25%, the lamps 28.9%, the throws 15%.
2. **Ask the broker for an estimate** and store it. Accurate, but nothing to check the 7501 against, and the estimate arrives when the broker gets around to it.
3. **Price each line from dated rate tables in code; read the 7501 with BDA; compare line by line.**

## Decision

- **Option 3.**
- **Classification is a person's decision.** `PUT /skus/{sku}/hts` sets a SKU's 10-digit HTS number with a basis (a ruling, the broker's advice, the GRI reasoning); who is the signed caller's ARN. `master.sku_classification` keeps the history (reasonable care). The factory's 6-digit HS code on the invoice is compared, and a mismatch is a problem on the estimate, not a correction.
- **Rates by date.** `master.hts_rate` holds each number's General rate with `effective_from` and `effective_to`; a revised rate closes the old row the day before. `master.tariff_action` holds the chapter 99 actions (number, rate, countries, HTS prefixes covered, exclusions, dates). A lookup always takes a day. Two rates in force on the same day for one number is an error, not a choice.
- **The schedule comes from the USITC HTS REST API** (`exportList` for the 4-digit heading), weekly, for the numbers our SKUs use. The 10-digit statistical line usually prints no rate: it inherits the rate of the nearest rated line above it, carried down through the indent. Additional duties appear only as footnote references ("See 9903.88.03"); they are kept for a person to see, and the action rates come from `master.tariff_action`, never from parsing footnotes.
- **Only ad valorem rates are computed** ("Free", "25%", "3.9%"). A specific or compound rate needs quantities in the HTS unit and goes to a person.
- **The estimator** (`truemargin/duty/estimate.py`, pure Python) prices each PO line on the shipment: its value converted to dollars and rounded to the whole dollar (as block 32 reports it), each applicable rate on that value rounded to the cent, MPF on the entry's total (0.3464%, floor and cap by fiscal year, a year missing from the table is refused) and HMF (0.125%, ocean). Lines it can't price (not mapped, not classified, no rate, no FX rate) are listed as problems and left out; nothing is guessed.
- **When.** An EventBridge rule on day 6's `ContainerLoaded` makes one departure estimate per shipment (a partial unique index enforces it). The entry date is the latest ETA, else ETD plus 35 days. Rate changes between the estimate day and the entry date are listed on the estimate. `POST /shipments/{ref}/duty-estimates` makes a new version on request (for a new ETA or a reclassification).
- **The 7501** is another blueprint in the day 2 pipeline (`truemargin-entry-summary`). The normalizer groups the tariff rows back into lines by line number (block 27), requires exactly one goods number per line, and checks the form's own arithmetic: rate times entered value per row, the line duties against block 37, MPF plus HMF against block 39, and 37 + 39 against block 40. Entry numbers are normalized to `XXX-NNNNNNN-N`; an entry number is stored once.
- **The comparison** sums each side by HTS number (a broker puts one invoice's goods of one number on one line; the estimate prices each PO line) and names each difference by cause: `classification`, `rates`, `value`, `mpf`, `hmf`. Cents that come only from rounding per PO line against rounding on the total are shown in the comparison's total and not raised.
- **Every difference raises an `ops.exception`** (`duty_vs_estimate`, stage `duty`, owner `controller`, as the day 21 taxonomy names it), keyed `duty:<entry>:<htsno|entry>:<kind>` so a re-read raises nothing twice. A 7501 with no estimate to compare with raises one too.
- **Booking is not resolving.** When the 7501 checks out and its shipment is known, doc-normalize puts `Entry Summary Filed` (source `truemargin`) on the default bus with duty, MPF and HMF, which day 17's posting rule books against the accrual. Its IAM grant allows that one source and detail-type. The exception stays open for the controller (a post-summary correction, a protest, a reclassification for next time).

## Consequences

- The estimate uses the ECB reference rate on the estimate day; the broker uses CBP's certified rate for the export date. On yuan lines the entered values differ by a few dollars, and that shows up as a `value` difference every time. It is honest, small, and the controller can see what caused it. Using CBP's certified rates would remove it; they are not in the build.
- Rates and actions in the tests and the article are illustrative and dated, configured for the example. The broker's classification and CBP's schedule on the day of entry govern.
- The USITC fixtures were written by hand in the export shape: hts.usitc.gov was not reachable from the build environment. `tests/contract/test_usitc.py` (`USITC_LIVE=1`) is the live check and has not been run.
- Chapter 99 actions are entered by a person from the Federal Register; nothing parses notices.
- Informal entries (value $2,500 or less, flat MPF) are flagged, not computed. Entry types other than 01 are read but not booked automatically.
- The continuous customs bond, drawback and post-summary corrections are described in the article, not built.
- MPF values for FY2026 and FY2027 are from CBP's notices; the table needs FY2028 before 2027-10-01 or estimates for later entries are refused.
- Nothing was deployed.
