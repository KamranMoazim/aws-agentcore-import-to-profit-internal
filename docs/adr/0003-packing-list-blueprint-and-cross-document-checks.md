# 0003: A packing list blueprint, weights and volumes as integers, and cross-document checks recomputed from the database

Status: accepted, day 3

## Context

The factory sends a packing list with its commercial invoice. The invoice says what was sold; the packing list says what was packed: carton numbers, cartons per line, units per carton, net and gross weight, carton size and cubic metres. The forwarder plans the container from it, the bill of lading copies its package count and gross weight, the shipper's verified gross mass (SOLAS VI/2, method 2) starts from it, and US customs expects the invoice or its packing list to say what is in each package and to give the marks and numbers of the packages (19 CFR 141.86(a)(3) and (e)).

In the running example both documents can look right and still disagree:

- Foshan's packing list prints 100 lamps, but 19 cartons of 5 is 95. The invoice bills 100.
- Dongguan's packing list prints a total gross weight of 693.4 kg. Its lines add up to 639.4 kg (two digits swapped).
- Bluewater booked one 40HC for 293 packages, 4,300 kg and 48 CBM, from PO quantities and quoted carton specs. The packing lists add up to 292 cartons, 4,489.9 kg and 57.017 CBM.

Questions: how to read the packing list, how to store weights and volumes, and where checks that need two or more documents run, given that the invoice and the packing list may arrive in one email or two weeks apart, in either order.

## Options

1. **One blueprint for "supplier documents"** that covers invoice and packing list fields. Fewer resources, but every field becomes optional, and BDA's classification (which blueprint matched) stops telling us what the document is.
2. **A second blueprint in the same BDA project.** BDA matches each document (or each split segment) to the blueprint that fits and names it in `matched_blueprint`. The normalize Lambda picks the parser by that name.
3. For cross checks: run them inside the normalize step for the document that just arrived, or **run them after the Map, from what is stored**, for every PO and shipment the documents touch.

## Decision

- **Option 2.** `truemargin/blueprints/packing_list.json` (27 fields, every one a string) is deployed as `truemargin-packing-list` into the existing `truemargin-documents` project. `lambdas/doc_normalize` keeps a map from blueprint name to saver; an unknown name goes to `needs_review` with `unknown_blueprint`.
- **The blueprint asks for printed figures, not calculated ones.** Quantity and volume instructions say "Do not calculate it", weights say "Not the per-carton figure". If BDA did the arithmetic, a copied quantity would come back corrected and the carton math check would have nothing to find.
- **Weights in whole grams, volumes in whole cm3, carton sizes in mm** (`truemargin/measures.py`), parsed from text with the same refusals as money (no decimal comma, no negative, no unknown unit). Pounds and cubic feet convert by their exact definitions. Totals are integer sums, so "do the lines add up" is an equality, with a stated slack only where packing lists really round: 0.1 kg on weights, and half a litre per carton on CBM, because factories round each carton's CBM to three decimals before multiplying (0.2057 becomes 0.206; 240 cartons print 49.440, not 49.368).
- **A packing list is stored as printed, mistakes included.** `docs.packing_list` keeps the totals row as stated; `docs.packing_list_line` keeps each line, and `packed_quantity` is a generated column (`cartons * units_per_carton`), the count the warehouse will find. The checks say what is wrong; a person decides.
- **Single-document checks** (`truemargin/packing.py`): carton math, carton numbers vs carton count, overlapping or missing carton numbers, net above gross, volume vs carton size, totals vs lines (with a "multiple of 9" hint for swapped digits), marks that don't carry the PO.
- **Cross-document checks** (`truemargin/crosscheck.py`, pure Python): invoice vs packing list per item, comparing the invoiced quantity with the *packed* quantity, and every packing list of a shipment against the container booked (internal volume, typical loadable volume, max payload, a US road planning limit) and against the booking's own estimates (packages exactly, weight and volume within 5%).
- **Cross checks run after the Map, from the database.** A new `CrossCheck` task gets the Map's summaries, finds the POs and shipments those documents touch, rebuilds the latest invoice and packing list per PO from stored rows, and replaces that scope's rows in `docs.cross_check`. The verdict is the same whichever document arrives first. A failure is caught (`CrossCheckFailed`) and does not fail the execution: the documents are already stored, and the next document for that PO reruns the checks.
- **The booking enters through a small API**, `POST /shipments` and `GET /shipments/{shipmentRef}` (IAM auth, Data API only), stored in a new `logistics` schema: `logistics.shipment` and `logistics.shipment_po`. The GET computes the load report and does not write.
- **Container figures live in code** (`truemargin/containers.py`: 20GP, 40GP, 40HC), with a CHECK constraint on `logistics.shipment.container_type` and a test that the two agree. They are typical ISO figures for planning, not a carrier's load plan.

## Consequences

- Each further document type (bill of lading on day 6, freight invoice on day 9, entry summary on day 8) is one more blueprint file, one more entry in the saver map, and its own checks. The workflow shape stays the same.
- PLAN.md puts shipment and container tables on day 6. Day 3 creates `logistics.shipment` and `logistics.shipment_po` because the load check needs a booking. Day 6 extends them (containers, B/L, milestones) with `ALTER TABLE`, rather than creating a second shipment table.
- A PDF holding both an invoice and a packing list (BDA splits it into two segments) is still stored as its first segment only, with `more_than_one_document_in_file`. `docs.extracted_field` is keyed by document and path, and both documents have an `invoice_number`, so storing both needs a segment column. Left for when a real factory sends one.
- The road limit (about 19,950 kg for a 40-foot box on a standard US chassis) is a planning figure. It produces a warning, never an error; the trucker's chassis and the state decide.
- `looks_transposed` is a hint added to a message. One random error in nine also differs by a multiple of 9, so it never decides anything.
- The recorded BDA outputs for both packing lists (`tests/fixtures/bda/pl_*.result.json`) follow the documented custom output shape and match the text printed on the generated PDFs (a test checks this), but they were not captured from a live BDA call. The first deploy should replace them with real output. No outside API was added today, so there is no sandbox account to set up.
- Nothing was deployed. `cdk synth` and the test suite (273 tests) pass.
