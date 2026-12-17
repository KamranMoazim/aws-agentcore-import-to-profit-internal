# The Packing List Is Where the Container's Truth Lives - Cartons, CBM and Checks Across Documents on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 3, upload the two invoices and the two packing lists, post the booking, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Foshan's packing list has a row that reads `241-259  LY-LP-2210  19  5  100 PCS`.

Cartons 241 to 259, ceramic lamps, 19 cartons, 5 lamps a carton, 100 lamps.

19 times 5 is 95.

The invoice for the same lamps bills 100. Yesterday that invoice passed every check against the PO, because the PO also says 100. Today the packing list shows the number nobody counted.

This is day 3 of TrueMargin, a 30-day build of an importer's back office on AWS. Oakline Home Co. has two factories filling one container. Yesterday Bedrock Data Automation read their invoices. Today it reads their packing lists, and the code holds the invoice, the packing list and the booked container against each other.

## Why the packing list is a separate document

The commercial invoice is about money: what was sold, at what price, under which terms. The packing list is about the goods: what is in each carton, what the cartons weigh, how much room they take. It's written in the factory's packing area, often by someone other than the person who wrote the invoice.

Everyone downstream works from the packing list, not the invoice:

| Who | What they take from the packing list |
| --- | --- |
| Freight forwarder | Cartons, gross weight and CBM to plan the container and book space |
| Ocean carrier | Package count and gross weight copied onto the bill of lading |
| Shipper | The verified gross mass (VGM): since 2016 a packed container isn't loaded without one, and the cargo weight it starts from is the packing list's gross weight |
| US customs | What is in each package, with the marks and numbers of the packages (19 CFR 141.86). When an examiner opens carton 247, the packing list says what should be in it |
| Warehouse | The count to receive against, carton by carton |
| You | Whether what was packed is what you were billed for |

When the invoice and the packing list disagree, the packing list is usually the one written next to the goods.

## Reading a packing list

| Column | Example | What it means |
| --- | --- | --- |
| C/No. | `241-259` | Carton numbers. Every carton in the shipment has one, and the marks on its side match |
| Ctns | `19` | Cartons on this line |
| Pcs/Ctn | `5` | Units in each carton, sometimes called the pack or master carton quantity |
| Qty | `100` | Units on the line. Should be cartons times units per carton |
| N.W. | `304.0` | Net weight: the goods alone |
| G.W. | `370.5` | Gross weight: goods plus cartons, inner boxes, polybags, pallets. Always at least the net |
| Meas. | `75x45x60` | Outside size of one carton, in cm |
| CBM | `3.857` | Cubic metres for the line: carton size times cartons |
| Marks | `OAKLINE / PO-1042 / NEWARK` | What's printed on the cartons. In a shared container it's how the warehouse knows which cartons are whose |

CBM is length times width times height in metres. A 55x55x68 cm carton is 0.55 x 0.55 x 0.68 = 0.2057 CBM.

Factories round that to 0.206 first and then multiply: 240 cartons of oak side tables print as `49.440`, not `49.368`. That isn't an error. A check that calls it one will be ignored by the second week.

A line with a part carton is two lines. Dongguan packs 150x200 throws 16 to a carton. 200 throws is 12 full cartons and one carton of 8, so its list has `21-32  12 x 16 = 192` and `33  1 x 8 = 8`. That's an honest packing list.

## How much fits in a container

| Box | Inside (L x W x H) | Inside | Loads well | Max cargo | US road, standard chassis |
| --- | --- | --- | --- | --- | --- |
| 20' standard (20GP) | 5.90 x 2.35 x 2.39 m | 33.2 CBM | about 28 CBM | about 28,250 kg | about 17,200 kg |
| 40' standard (40GP) | 12.03 x 2.35 x 2.39 m | 67.7 CBM | about 58 CBM | about 26,730 kg | about 19,950 kg |
| 40' high cube (40HC) | 12.03 x 2.35 x 2.70 m | 76.3 CBM | about 68 CBM | about 26,580 kg | about 19,950 kg |

Three things in that table surprise people:

- **Nobody fills the inside volume.** Cartons don't fit the box exactly, the doors need room, and the top row is kept light so nothing gets crushed. Forwarders plan with about 85%.
- **The road limit bites before the box does.** A 40-foot box may carry about 26,600 kg, but a US truck on a standard chassis is held to 80,000 lb gross, so about 19,950 kg of cargo is a common planning figure. Furniture never gets near it. Tiles and ironware do.
- **Every carrier's figures differ a little.** These are typical. The forwarder's load plan and the carrier's limits win.

Shipping less than a container (LCL) is priced per revenue ton, "W/M": the larger of cubic metres and metric tonnes. Dongguan's 33 cartons alone would be 3.720 CBM and 0.639 tonnes, so they'd pay for 3.720. Light, bulky goods pay by volume.

## What a mismatch usually means

| What you see | What it usually means |
| --- | --- |
| Cartons times units per carton isn't the quantity | The quantity was copied from the PO or invoice, not counted. Or a carton is missing from the list |
| Invoice quantity above the packed quantity | A short shipment billed in full. You'll find it at the warehouse three weeks later, after paying the 70% balance |
| Packed quantity above the invoice | Free spares or replacements nobody declared. To customs, they're goods the invoice doesn't declare |
| An item on one document and not the other | A mixed-up line or a carton from another order |
| Totals that don't equal the lines | A typo in the totals row. That row feeds the bill of lading and the VGM |
| Net weight above gross | Two columns swapped |
| Carton numbers overlap or skip | Lost cartons, or two lines claiming the same box |
| Cubic metres far above the booking | The booking was made from estimates. The forwarder needs the real figures before the bill of lading is drafted, and sometimes a bigger box |

## The running example

Two factories, one 40-foot high cube, three planted problems:

| Document | What it says | What the code finds |
| --- | --- | --- |
| Foshan packing list LY-PL-260918 | Lamps: 19 cartons x 5, quantity `100` | `carton_math`: 19 x 5 = 95 |
| Foshan invoice LY-CI-260918 vs its packing list | 100 lamps billed | `invoiced_vs_packed`: 100 invoiced, 95 packed. The quantity column agrees with the invoice; the cartons don't |
| Dongguan packing list BW2026-1107-PL | Total gross weight `693.4` | `total_gross_weight`: the lines add up to 639.4 kg. The difference, 54.0, is a multiple of 9: two digits swapped |
| Bluewater's booking vs both packing lists | Booked 293 packages, 4,300 kg, 48 CBM | `booked_packages_differ` (292 packed) and `booked_volume_differs` (57.017 CBM, +18.8%). Weight is 4,489.9 kg, inside 5% |

The 293 the booking expected was 240 table cartons + 20 lamp cartons + 33 throw cartons. The 20 came from 100 lamps divided by 5. The packing list has 19. The booking and the packing list point at the same missing carton.

The load itself is fine: 57.017 CBM in a 40HC is 83.8% of what loads well, and 4,489.9 kg is 22.5% of the road limit. On paper a 40-foot standard would take it at 98%. Nobody plans a box that tight.

## What I built

![TrueMargin day 3](../diagrams/day03-packing-lists-cartons-and-cbm.png)

```
Factory email: invoice + packing list
  -> S3, EventBridge, Step Functions      unchanged from day 2: one execution per file, Map per PDF
       Bedrock Data Automation            one project, two blueprints; BDA names the one that matched
       Normalize Lambda                   picks the parser by blueprint; packing list: carton math, totals,
                                          carton numbers, net vs gross, CBM vs carton size
       CrossCheck Lambda (new, after Map) invoice vs packing list per PO; every packing list in the
                                          shipment vs the container booked
  -> Aurora                               docs.packing_list, docs.packing_list_line, docs.cross_check,
                                          logistics.shipment, logistics.shipment_po
Buyer
  -> API Gateway (IAM) -> Shipment API    POST /shipments: the booking
                                          GET /shipments/SHP-1042: totals, fill, VGM estimate, every check
```

New code:

- `truemargin/blueprints/packing_list.json`: the packing list blueprint, 27 fields, all strings.
- `truemargin/measures.py`: weights in grams, volumes in cm3, carton sizes in mm, read from text.
- `truemargin/containers.py`: 20GP, 40GP and 40HC as data; fill, VGM estimate, smallest box that fits, LCL revenue tons.
- `truemargin/packing.py`: parses a packing list and checks it on its own.
- `truemargin/crosscheck.py`: invoice against packing list, and the shipment against the container.
- `db/migrations/V004__packing_lists.sql`, `db/packing_repo.py`, `db/shipments_repo.py`.
- Two Lambdas: `doc_crosscheck` (a new last step in the workflow) and `shipment_api`.

## How it works (follow the numbers)

1. The factory emails the invoice and the packing list.
2. S3 sends "Object Created" to EventBridge.
3. One Step Functions execution per file, a Map per PDF, as on day 2.
4. BDA reads each PDF with whichever blueprint matches: commercial invoice or packing list.
5. The normalize Lambda looks at the blueprint name and picks the parser. A packing list is checked on its own: carton math, carton numbers, totals, net vs gross, volume vs carton size, marks.
6. After the Map, the CrossCheck Lambda gets every document's summary.
7. Packing list lines are stored in grams and cubic centimetres, with each field's page and box.
8. CrossCheck rebuilds the latest invoice and packing list for each PO from the database, compares them, adds up every packing list in the shipment against the booked container, and replaces the old verdicts.
9. The buyer records the forwarder's booking with `POST /shipments`.
10. `GET /shipments/SHP-1042` returns the totals, the fill, the VGM estimate and every check.

## The key code

### Ask BDA what is printed, not what is right

```json
"quantity": {
  "type": "string",
  "inferenceType": "explicit",
  "instruction": "Total quantity on this line as printed in the quantity column, without the unit. Do not calculate it."
}
```

A model that reads `19  5  100` might helpfully return 95. Then the copied quantity disappears and the check has nothing to find. We want the document's mistakes, exactly as printed. The volume instruction says the same, and the weights say "Not the per-carton figure".

### The cartons are the count

```python
@property
def packed_quantity(self) -> int:
    """What the cartons hold: the count a warehouse will find."""
    return self.cartons * self.units_per_carton
```

The database computes it too, so no code path can store a different number:

```sql
packed_quantity   integer GENERATED ALWAYS AS (cartons * units_per_carton) STORED,
```

On its own, a packing list whose cartons don't multiply out is an error:

```python
if ln.packed_quantity != ln.stated_quantity:
    out.append(Check(
        "carton_math", "error",
        f"{ln.item_code}: {ln.cartons} cartons x {ln.units_per_carton} = {ln.packed_quantity}, "
        f"but the quantity column says {ln.stated_quantity}. Either cartons are missing from the "
        f"list, or the quantity was copied from the invoice instead of counted",
        f"{path}.quantity"))
```

### Invoice against packing list: compare with what was packed

```python
packed = sum(ln.packed_quantity for ln in lines)
listed = sum(ln.stated_quantity for ln in lines)
if packed != qty:
    copied = " The packing list's quantity column agrees with the invoice; its cartons don't." \
        if listed == qty else ""
    out.append(Check("invoiced_vs_packed", "error",
                     f"{code}: {qty} invoiced, {packed} packed "
                     f"({' + '.join(f'{ln.cartons} x {ln.units_per_carton}' for ln in lines)}).{copied}",
                     f"line_items[{lines[0].line_no - 1}].quantity"))
elif listed != qty:
    out.append(Check("pl_quantity_typo", "warning",
                     f"{code}: cartons hold {packed} as invoiced, but the quantity column says {listed}",
                     f"line_items[{lines[0].line_no - 1}].quantity"))
```

Comparing the invoice with the quantity column would pass: both say 100. Comparing with the cartons finds the 5 lamps. When the cartons agree and only the column is off, it's a typo on the packing list, and only a warning.

Dongguan's throws are on two packing list lines and one invoice line. The check sums per item, so `12 x 16 + 1 x 8` matches 200.

### Rounding that's allowed, and rounding that isn't

```python
VOLUME_SLACK_PER_CARTON_CM3 = 500
```

```python
slack = ln.cartons * VOLUME_SLACK_PER_CARTON_CM3 + VOLUME_SLACK_PER_CARTON_CM3
if abs(from_size - ln.volume_cm3) > slack:
```

Half a litre per carton covers a factory rounding each carton's CBM to three decimals. The oak tables are 72 litres apart (49.440 vs 49.368) on 240 cartons, and the slack is 120.5 litres. Weight totals get 0.1 kg and the CBM total a litre per line. Nothing else gets slack.

### The cross check runs after the Map, from the database

```python
cross = invoke("CrossCheck", self.crosscheck,
               payload=sfn.TaskInput.from_object({"documents": sfn.JsonPath.object_at("$.results")}),
               result_path="$.crossCheck")
cross.add_catch(sfn.Pass(self, "CrossCheckFailed").next(done_ok), errors=["States.ALL"],
                result_path="$.crossCheckError")
definition = intake.next(each).next(cross).next(done_ok)
```

The invoice and the packing list may come in one email or two weeks apart, in either order. So the check never trusts the event that woke it. It finds the POs the documents belong to, rebuilds the latest invoice and packing list for each from stored rows, and replaces that PO's verdict. Packing list first: nothing to compare, the shipment says it's waiting. Invoice later: the same `invoiced_vs_packed` as if both had come together. A test does exactly that.

A failed cross check doesn't fail the run. The documents are already stored, and the next document for that PO runs the checks again.

## The gotcha: the 3 in 0.36

My first volume parser stripped everything but the unit letters. Cubic metres are sometimes written `M3`, so I kept the digit 3:

```python
unit = re.sub(r"[^A-Z3]", "", text.upper()) or default_unit.upper()
```

Then `0.36 CBM` came back as unit `3CBM`, which isn't a unit, and the parser refused a perfectly good packing list. Any volume with a 3 in it would have failed. 49.440 would have passed, which is how a bug like this hides.

The fix reads the number first, then takes the unit from what's left:

```python
rest = (t[:m.start()] + t[m.end():]).upper()
return value, re.sub(r"[^A-Z0-9]", "", rest)
```

There's a parametrized test with `0.36 M3` in it now, and Hypothesis feeds the parser CBM figures from 0.000 to 999.999.

## Testing it without AWS

273 tests now, 130 new:

- Weights, volumes and carton sizes from text: kg, lb, CBM, cubic feet, cm, mm and inches, and the ones refused (`12,50 KGS`, `55-55-68`). Hypothesis: any kg figure to three decimals becomes exact grams, any CBM figure exact cm3, and swapping two adjacent digits always gives a multiple of 9.
- Container figures are consistent (inside volume is length x width x height, loadable below inside, road limit below payload). Revenue tons are never less than either measure, and more cargo never costs less.
- The packing list blueprint: 27 string fields, and the instructions that keep BDA from doing the arithmetic.
- Every single-document check, one at a time. Hypothesis builds random packing lists that are right, with factory rounding, and asserts no check fires. It also asserts one carton more or less on a line is always caught.
- Invoice against packing list: the running example, a typo, over-packed, a missing item, an undeclared item, a packing list for another invoice.
- The load check: the running example, a 20-foot box, just over what loads well in a 40GP, the road limit, the payload limit, two boxes, and the 5% booking tolerance (Hypothesis).
- On a real Postgres: the normalize Lambda routing a packing list by its blueprint, `packed_quantity` generated by the database, the mistyped total stored as printed, a duplicate packing list number, an unknown PO, a seller who isn't the PO's supplier, cross checks in both orders, and the shipment API end to end.
- The workflow walked with stubbed tasks: CrossCheck runs once, after every document, and a failure lands in `CrossCheckFailed` with the run still green. IAM: the two new Lambdas can use the Data API and nothing else.

The recorded BDA outputs for the packing lists follow BDA's documented output shape and match the text printed on the generated PDFs, word for word. They weren't captured from a live call.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
python scripts/make_documents.py
for f in ci-fsly-260918 ci-dgbw-bw261107 pl-fsly-260918 pl-dgbw-bw261107; do
  aws s3 cp docs/examples/shipment-1042/$f.pdf s3://$INBOX/uploads/
done
awscurl --service execute-api -X POST -d @tests/fixtures/example/po_1042.json "$API_URL/purchase-orders"
awscurl --service execute-api -X POST -d @tests/fixtures/example/po_1043.json "$API_URL/purchase-orders"
awscurl --service execute-api -X POST -d @tests/fixtures/example/booking_shp_1042.json "$API_URL/shipments"
awscurl --service execute-api "$API_URL/shipments/SHP-1042"
```

Post the POs and the booking before uploading, so the packing lists find their POs. Uploading any of the four PDFs again runs the cross checks again, without a second BDA job.

What you should see:

| You try | What should happen |
| --- | --- |
| Upload the Foshan packing list | Document `needs_review`, check `carton_math`: 19 cartons x 5 = 95, the quantity column says 100 |
| Upload the Dongguan packing list | `needs_review`, `total_gross_weight`: lines add up to 639.4 kg, the total says 693.4 kg, with the swapped-digits hint |
| Both invoices and both packing lists in | `docs.cross_check`: PO-1042 `invoiced_vs_packed` (100 invoiced, 95 packed); PO-1043 nothing |
| `GET /shipments/SHP-1042` | `1 x 40HC`, 292 packages, `grossKg` 4489.9, `volumeCbm` 57.017, `volumeUsedPct` 83.8, `vgmEstimateKg` 8389.9; checks `booked_packages_differ` and `booked_volume_differs` |
| Packing list in, invoice not yet | PO-1042 has no cross checks; the shipment says `waiting_for_packing_list` until both POs have one |
| `POST /shipments` with `"container_type": "45HC"` | 400, unknown container type |

[Image: workflow-graph.png - the Step Functions graph with the Map, then CrossCheck]

[Image: load-report.png - the GET /shipments/SHP-1042 response]

[Image: cross-checks.png - a query of docs.cross_check showing the lamp line]

Cost: one more blueprint is free until it reads a page. Two one-page packing lists a container add cents in BDA, plus one Lambda call per file for the cross check.

## Close

The invoice is what the factory wants paid for. The packing list is what went in the box. Today the system reads both, recomputes every total, and holds them against each other and against the container.

The 5 lamps are now a known problem before the ship sails, not a surprise at the warehouse. Day 11's receiving and day 12's three-way match will close the loop. The 70% balance is due against the bill of lading, so the claim should be made now.

Tomorrow: the item codes on these documents are the factory's, not ours. `LY-LP-2210` is a sage lamp to Foshan and `LAMP-CER-SAGE` to Oakline. Matching them with pgvector, once, with a person confirming.

Have you ever received fewer cartons than the packing list said, or more?
