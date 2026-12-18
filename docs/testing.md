# Testing TrueMargin, module by module

How to check each of the 30 days, what you should see, and what to save. Every day has two levels:

1. **Local, no AWS.** The tests. Free, runs in Docker, no account needed.
2. **On AWS.** Deploy, try each row of the day's "What you should see" table, and take the screenshots the article marks with `[Image: ...]`.

The expected results come from the tests, not from a real AWS run. Nothing has been deployed yet, so the first deploy is where the articles get checked. Where AWS shows something different, note it, and fix the code or the article before that day is posted.

## Setup (Docker only)

Start the test database, then open a toolbox shell with Python, Node, the AWS CLI and Docker inside. Run these from the repo folder on your Mac:

```
docker compose up -d db
docker network ls --format '{{.Name}}' | grep _default
```

Use the network name it prints in place of `NETWORK` below:

```
docker run -it --rm --network NETWORK -e TRUEMARGIN_PG_DSN=postgresql://postgres:postgres@db:5432/truemargin_test -v "$PWD":/app -v ~/.aws:/root/.aws -v /var/run/docker.sock:/var/run/docker.sock -w /app python:3.13 bash
```

Inside that shell, once per session:

```
apt-get update -qq && apt-get install -y -qq nodejs npm docker.io zip > /dev/null
pip install -q -r requirements-dev.txt awscli awscurl
```

Every command below runs inside that shell. `exit` closes it; `docker compose down` stops the database.

## Level 1: the tests

| What | Command |
| --- | --- |
| Everything | `python3 -m pytest` |
| Everything except the ones that call public APIs | `python3 -m pytest -m "not slow"` |
| One module | the module's command below |
| One day | the day's command below |
| The CDK app builds | `npx -y aws-cdk synth --quiet` |

Expected today: about 2,488 passed and 3 skipped. Tests under `tests/db` skip themselves if the database isn't running, so check the skipped count: more than 3 means Postgres wasn't reached.

**Save:** the last lines of the full run, as text:

```
python3 -m pytest 2>&1 | tail -5 > docs/test-runs/$(date +%F)-pytest.txt
```

(Create `docs/test-runs/` first with `mkdir -p docs/test-runs`.)

## Level 2: on AWS

### Before the first deploy

- Use a sandbox account, not one with anything else in it.
- The day 30 evidence bucket uses S3 Object Lock in COMPLIANCE mode, 7 years by default. Nobody can delete a locked file early, not even you. For a trial, always deploy with a 1-day retention:

```
npx -y aws-cdk bootstrap
npx -y aws-cdk deploy --all -c evidence_retention_days=1
```

- Where a day's steps say to deploy, you only need to if you haven't already, and always with the 1-day flag.
- CDK doesn't remember `-c` values between deploys. When a later day adds one (an alarm email, the policy mode), repeat the earlier ones in the same command, or that setting goes back to its default.
- The app deploys as five stacks (Data, App, Payments, Evals, Evidence) with all 30 days in them. You deploy once and then check the days in order. If a result differs from an early day's table, check whether a later day changed that behaviour before you call it a bug.

### What to save

| What | Where | How |
| --- | --- | --- |
| Each `[Image: name.png - ...]` in the article | `docs/articles/images/NN/name.png` (NN is the day, two digits) | Screenshot of the console, the response or the screen the marker describes |
| Your result for each table row | `docs/test-runs/aws-NN.md` | Copy the table and add a column: what you saw, pass or differs |
| The deploy outputs (API URLs) | `docs/test-runs/aws-outputs.txt` | `aws cloudformation describe-stacks --query "Stacks[].Outputs" > docs/test-runs/aws-outputs.txt`. Keep this file out of the public repo |

Before saving a screenshot, crop or blur the account ID, ARNs, email addresses, access tokens and API URLs. The images go into public articles.

### When you're done

```
npx -y aws-cdk destroy --all
```

Some things stay on purpose and keep costing a little until you remove them by hand:

- Two KMS keys (`alias/truemargin-data`, `alias/truemargin-evidence`): about $1 a month each. Schedule them for deletion in the KMS console (7 days minimum).
- The Aurora final snapshot: delete it in the RDS console under Snapshots.
- The S3 buckets kept on destroy (documents, debit notes, evidence): empty and delete them. The evidence bucket can only be emptied after its retention ends, which is why the trial uses 1 day.
- The Cognito user pool for the inbox.

## Module 1: Supplier documents (days 1 to 5)

Test the whole module:

```
python3 -m pytest tests/contract/test_data_api_executor.py tests/db/test_migrations.py tests/db/test_po_api.py tests/infra/test_stacks.py tests/unit/test_incoterms.py tests/unit/test_make_documents.py tests/unit/test_migrate.py tests/unit/test_money.py tests/unit/test_purchasing.py tests/db/test_documents.py tests/infra/test_documents.py tests/unit/test_bda.py tests/unit/test_invoices.py tests/unit/test_mail.py tests/db/test_packing.py tests/infra/test_packing.py tests/unit/test_containers.py tests/unit/test_crosscheck.py tests/unit/test_measures.py tests/unit/test_packing.py tests/contract/test_titan.py tests/db/test_items.py tests/infra/test_items.py tests/unit/test_item_text.py tests/unit/test_sku_match.py tests/unit/test_uom.py tests/contract/test_gateway_client.py tests/db/test_doc_flags.py tests/infra/test_reviewer.py tests/unit/test_flags.py tests/unit/test_injection.py tests/unit/test_payment_terms.py tests/unit/test_reviewer_agent.py
```

### Day 1: Incoterms Decide When the Inventory Is Yours - an Importer's Back Office on Aurora Serverless v2

Article: [01-incoterms-decide-when-the-inventory-is-yours.md](articles/01-incoterms-decide-when-the-inventory-is-yours.md)

Local:

```
python3 -m pytest tests/contract/test_data_api_executor.py tests/db/test_migrations.py tests/db/test_po_api.py tests/infra/test_stacks.py tests/unit/test_incoterms.py tests/unit/test_make_documents.py tests/unit/test_migrate.py tests/unit/test_money.py tests/unit/test_purchasing.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
python scripts/make_documents.py
```

Then post PO-1042 with any SigV4 client, for example `awscurl`:

```bash
awscurl --service execute-api -X POST -d @tests/fixtures/example/po_1042.json "$API_URL/purchase-orders"
awscurl --service execute-api "$API_URL/purchase-orders/PO-1042"
```

What you should see:

| You try | What should happen |
| --- | --- |
| POST PO-1042 | 201, total 13840.00, instalments 4152.00 and 9688.00, on_books_at loaded_on_board, one container warning |
| POST PO-1042 again | 409, already exists |
| POST with an empty named place | 400, no_named_place |
| GET PO-1043 | Total 44300.00 CNY |
| First call after 10 idle minutes | Slow (resuming), then 200 |
| Unsigned request | 403 from API Gateway |

Idle cost: about $3 a month for the KMS key, the secret, storage and logs. No NAT gateway.

Save to `docs/articles/images/01/`:

- [ ] `po-1042-created.png`: the 201 response with instalments and on_books_at
- [ ] `aurora-paused.png`: the cluster at 0 ACU in CloudWatch ServerlessDatabaseCapacity

### Day 2: A Factory Invoice Is a Contract. Read It Like One - Bedrock Data Automation, Step Functions and a Hash

Article: [02-a-factory-invoice-is-a-contract.md](articles/02-a-factory-invoice-is-a-contract.md)

Local:

```
python3 -m pytest tests/db/test_documents.py tests/infra/test_documents.py tests/unit/test_bda.py tests/unit/test_invoices.py tests/unit/test_mail.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
python scripts/make_documents.py
aws s3 cp docs/examples/shipment-1042/ci-fsly-260918.pdf s3://$INBOX/uploads/
aws s3 cp docs/examples/shipment-1042/ci-dgbw-bw261107.pdf s3://$INBOX/uploads/
```

For email instead, deploy with `-c inbox_domain=docs.yourdomain.com`, point the domain's MX record at `inbound-smtp.us-east-1.amazonaws.com`, and run `aws ses set-active-receipt-rule-set --rule-set-name truemargin-inbound` once.

What you should see:

| You try | What should happen |
| --- | --- |
| Upload the Foshan invoice | Execution succeeds; document `extracted`, no checks; invoice LY-CI-260918, 13,840.00 USD, linked to PO-1042 |
| Upload the Dongguan invoice | `extracted`, currency CNY, warnings `named_place_differs` and one `low_confidence` if BDA is unsure of an HS code |
| Upload the same file again | `SkipDuplicate`, no BDA job, a second sighting |
| Edit the SWIFT code in a copy and upload | `needs_review`, `bank_details_changed` |
| Upload a photo of a cat as `.pdf` | Skipped: does not start like a PDF |

Cost: BDA custom output is billed per page, so two one-page invoices a container is cents. Step Functions standard transitions, a few hundred Lambda calls and the S3 objects are cents too.

Save to `docs/articles/images/02/`:

- [ ] `workflow-graph.png`: the Step Functions graph with the Map, the poll loop and Normalize
- [ ] `extracted-fields.png`: a query of docs.extracted_field showing value, confidence, page and box

### Day 3: The Packing List Is Where the Container's Truth Lives - Cartons, CBM and Checks Across Documents on AWS

Article: [03-the-packing-list-is-where-the-containers-truth-lives.md](articles/03-the-packing-list-is-where-the-containers-truth-lives.md)

Local:

```
python3 -m pytest tests/db/test_packing.py tests/infra/test_packing.py tests/unit/test_containers.py tests/unit/test_crosscheck.py tests/unit/test_measures.py tests/unit/test_packing.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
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

Cost: one more blueprint is free until it reads a page. Two one-page packing lists a container add cents in BDA, plus one Lambda call per file for the cross check.

Save to `docs/articles/images/03/`:

- [ ] `workflow-graph.png`: the Step Functions graph with the Map, then CrossCheck
- [ ] `load-report.png`: the GET /shipments/SHP-1042 response
- [ ] `cross-checks.png`: a query of docs.cross_check showing the lamp line

### Day 4: Your Supplier's SKU Is Not Your SKU - Titan Embeddings, pgvector in Aurora and a Person Who Confirms Once

Article: [04-your-suppliers-sku-is-not-your-sku.md](articles/04-your-suppliers-sku-is-not-your-sku.md)

Local:

```
python3 -m pytest tests/contract/test_titan.py tests/db/test_items.py tests/infra/test_items.py tests/unit/test_item_text.py tests/unit/test_sku_match.py tests/unit/test_uom.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
make live-titan
awscurl --service execute-api "$API_URL/item-matches"
awscurl --service execute-api -X POST "$API_URL/sku-mappings" \
  -d '{"supplier_code":"FSLY","item_code":"LY-LP-2210","sku":"LAMP-CER-SAGE","supplier_uom":"PCS","base_per_uom":1}'
awscurl --service execute-api -X POST -d @tests/fixtures/example/quote_fsly_q261120.json "$API_URL/item-matches"
```

Enable Titan Text Embeddings V2 in the Bedrock console first. Documents stored before today aren't matched yet: upload each of the four day 2 and 3 PDFs again. The workflow sees a duplicate, skips BDA, and `MatchItems` matches it.

What you should see:

| You try | What should happen |
| --- | --- |
| `GET /item-matches` after the day 2 and 3 documents | Four open codes, each with the right SKU first. `BW-TH-15020` shows `THROW-LIN-130` second with `size 150x200cm vs 130x170cm` |
| Confirm `LY-LP-2210` as `LAMP-CER-SAGE`, PCS, 1 | 201, `rematched` 2: the invoice line and the packing list line are now exact. The packing list's lamps are 95 |
| Confirm `LY-ST-0458` too, then post the quote | Summary: 1 exact, 3 suggested, 1 unknown, 1 usable. The mirror is `no_similar_sku` |
| Confirm `LY-LP-2210-S2` as `LAMP-CER-SAGE`, SET, 2 | The quote line turns exact: base quantity 100, cost per base unit 2100 cents |
| Confirm `LY-ST-0458-WN` as `OAK-SIDE-NAT` with no reason | 403: `differs from OAK-SIDE-NAT (colour walnut vs natural)` |
| Confirm the same code twice | 409, already mapped |

Cost: Titan embeds each new text once. The whole running example is about 300 tokens, so fractions of a cent. Aurora stores the vectors; there's no separate vector database to pay for.

Save to `docs/articles/images/04/`:

- [ ] `review-queue.png`: the GET /item-matches response with the throws' size conflict
- [ ] `quote-matched.png`: the POST /item-matches response for the quote
- [ ] `live-titan.png`: the make live-titan table with Titan's real similarities

### Day 5: The Invoice That Asked My Agent to Approve It - Exceptions in Code and a Read-Only Agent on AgentCore

Article: [05-the-invoice-that-asked-my-agent-to-approve-it.md](articles/05-the-invoice-that-asked-my-agent-to-approve-it.md)

Local:

```
python3 -m pytest tests/contract/test_gateway_client.py tests/db/test_doc_flags.py tests/infra/test_reviewer.py tests/unit/test_flags.py tests/unit/test_injection.py tests/unit/test_payment_terms.py tests/unit/test_reviewer_agent.py
```

On AWS:

```bash
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
python3 scripts/make_documents.py
aws s3 cp docs/examples/shipment-1042/ci-fsly-260918-r1.pdf s3://$INBOX/uploads/
aws s3 cp docs/examples/shipment-1042/ci-fsly-260918-b.pdf s3://$INBOX/uploads/
aws bedrock-agentcore invoke-agent-runtime --agent-runtime-arn $REVIEWER_ARN \
  --payload '{"documentId": 7}' --cli-binary-format raw-in-base64-out review.json
```

You need Bedrock model access to Claude Sonnet 5 in us-east-1 in the account you deploy to. Nothing else.

What you should see:

| You try | What should happen |
| --- | --- |
| Upload the revised invoice | `needs_review`; four exceptions: price 80.00 and quantity 485.00 (AP clerk), Incoterm 10,253.00 and HS code (ops) |
| Upload the copy with new bank details | `needs_review`; bank change and instruction (controller), terms and duplicate (AP clerk), 9,688.00 each |
| Run the same execution again | No new rows in `ops.exception`, no new events |
| Invoke the reviewer on the copy | An explanation that quotes the planted line and ends with "What a person must decide"; `actionsTaken` is empty |
| Query `ops.exception` after the review | Exactly what was there before |

Cost: AgentCore Runtime bills for the time a session is active, and a review is a few seconds. The model reads a few thousand tokens a review. The Gateway, Lambdas and events are cents.

Save to `docs/articles/images/05/`:

- [ ] `exceptions-query.png`: ops.exception for the two Foshan documents, with owners and amounts
- [ ] `reviewer-output.png`: the reviewer's explanation of the fraud copy, quoting the planted line
- [ ] `gateway-tools.png`: the Gateway console showing one target and three tools

## Module 2: Inbound logistics and landed cost (days 6 to 10)

Test the whole module:

```
python3 -m pytest tests/db/test_tracking.py tests/infra/test_tracking.py tests/unit/test_bills_and_free_time.py tests/unit/test_container_numbers.py tests/unit/test_milestones.py tests/unit/test_terminal49.py tests/db/test_delays.py tests/infra/test_delays.py tests/unit/test_delay_draft.py tests/unit/test_delays.py tests/unit/test_order_impact.py tests/unit/test_shopify.py tests/contract/test_usitc.py tests/db/test_duty.py tests/infra/test_duty.py tests/unit/test_duty.py tests/db/test_freight.py tests/infra/test_freight.py tests/unit/test_freight.py tests/db/test_landed_cost.py tests/infra/test_landed_cost.py tests/unit/test_landed_cost.py
```

### Day 6: One State Machine Per Container - Bills of Lading, Milestones and Free Time on AWS

Article: [06-one-state-machine-per-container.md](articles/06-one-state-machine-per-container.md)

Local:

```
python3 -m pytest tests/db/test_tracking.py tests/infra/test_tracking.py tests/unit/test_bills_and_free_time.py tests/unit/test_container_numbers.py tests/unit/test_milestones.py tests/unit/test_terminal49.py
```

On AWS:

```bash
npx -y aws-cdk deploy --all -c evidence_retention_days=1
aws secretsmanager put-secret-value --secret-id truemargin/terminal49 \
  --secret-string '{"api_key":"YOUR_KEY","webhook_secret":""}'
awscurl --service execute-api -X PUT "$API_URL/shipments/SHP-1042/bills" \
  -d '{"carrierScac":"ONEY","masterBl":"YOUR_REAL_MASTER_BL","houseBl":"BWFNYC2611087","vessel":"MERIDIAN HARMONY","voyage":"071E"}'
awscurl --service execute-api "$API_URL/shipments/SHP-1042/tracking"
```

Use a real master B/L or container number that's at sea now: Terminal49 tracks real containers, and SHP-1042's numbers are made up. On the free plan, wait for the next poll (or invoke `truemargin-t49-poll` by hand).

What you should see:

| You try | What should happen |
| --- | --- |
| `PUT .../bills` with only `houseBl` | 202, the house B/L stored, no tracking request, and a message to ask the forwarder for the master |
| `PUT .../bills` with master equal to house | 400 |
| `POST .../containers` with `ONEU7093187` | 400, with `"suggestion": "ONEU7039187"` |
| A real master B/L | A tracking request `pending`, then `created`, then one journey execution per container |
| `GET .../tracking` | Each container with its state, every milestone with its time or `implied`, the ETA history and the flags |
| The Step Functions console | `SHP-...-<container>` waiting on the next milestone |
| `POST /webhooks/terminal49` with a wrong signature | 401, nothing written |

Cost: a Standard execution for a container's whole journey is about 25 state transitions, a fraction of a cent. The poll is 12 Lambda calls a day. Terminal49's free plan tracks a handful of containers; more needs a paid plan.

Save to `docs/articles/images/06/`:

- [ ] `docs/diagrams/day06-one-state-machine-per-container.png`: 
- [ ] `journey-execution.png`: one container's execution, waiting on "Wait vessel_arrived"
- [ ] `tracking-response.png`: the GET /shipments/SHP-1042/tracking response

### Day 7: The Ship Is Late. Which Customers Are? Delay Rules, Shopify Orders and One Agent on AWS

Article: [07-the-ship-is-late-which-customers-are.md](articles/07-the-ship-is-late-which-customers-are.md)

Local:

```
python3 -m pytest tests/db/test_delays.py tests/infra/test_delays.py tests/unit/test_delay_draft.py tests/unit/test_delays.py tests/unit/test_order_impact.py tests/unit/test_shopify.py
```

On AWS:

```bash
npx -y aws-cdk deploy --all -c agent_model_id=us.anthropic.claude-sonnet-5 -c evidence_retention_days=1
aws secretsmanager put-secret-value --secret-id truemargin/shopify \
  --secret-string '{"shop":"your-dev-store","token":"shpat_..."}'
awscurl --service execute-api "$API_URL/shipments/SHP-1042/delays"
```

The deploy builds the agent image for arm64, so it needs Docker. Check the model ID and that the account has access to it before deploying. The Shopify token is from a custom app with `read_orders`, `read_products` and `read_inventory` and nothing else.

What you should see:

| You try | What should happen |
| --- | --- |
| An ETA update of 1 or 2 days | Nothing announced; `GET .../delays` shows `watch` |
| An ETA update that makes it 3+ days late | One `Shipment Delayed` event, a `shipment_delayed` flag, an impact with status `drafted` or `draft_refused` |
| The same ETA again | Nothing new |
| `GET .../delays` | The assessment now, the delay that triggered it, the facts and the draft |
| `POST /delay-impacts/{id}/review` with `approved` | 200, `reviewedBy` is your role's ARN, whatever the body says |
| Approving a refused draft | 409 |
| The Shopify secret left empty | The impact still stored, with "Shopify is not connected yet" in its notes |

Cost: one model call per announced delay, a few thousand tokens. The rule is a few database reads per ETA update.

Save to `docs/articles/images/07/`:

- [ ] `docs/diagrams/day07-the-ship-is-late-which-customers-are.png`: 
- [ ] `delay-impact.png`: the GET /shipments/SHP-1042/delays response with the late orders and the draft
- [ ] `agentcore-runtime.png`: the runtime in the AgentCore console

### Day 8: Duty Is Per Line, and the Date Matters: HTS Rates, Section 301 and the Broker's 7501 on AWS

Article: [08-duty-is-per-line-and-the-date-matters.md](articles/08-duty-is-per-line-and-the-date-matters.md)

Local:

```
python3 -m pytest tests/contract/test_usitc.py tests/db/test_duty.py tests/infra/test_duty.py tests/unit/test_duty.py
```

On AWS:

```bash
npx -y aws-cdk deploy --all -c evidence_retention_days=1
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

Cost: the sync is a handful of HTTP calls a week. The estimate is a few database reads per container. The 7501 is one BDA page per entry.

Save to `docs/articles/images/08/`:

- [ ] `docs/diagrams/day08-duty-is-per-line-and-the-date-matters.png`: 
- [ ] `duty-view.png`: the GET /shipments/SHP-1042/duty response with the three differences

### Day 9: The Freight Bill Arrives After the Profit Report: Accruing Freight at the Quote and Checking the Forwarder's Bill on AWS

Article: [09-the-freight-bill-arrives-after-the-profit-report.md](articles/09-the-freight-bill-arrives-after-the-profit-report.md)

Local:

```
python3 -m pytest tests/db/test_freight.py tests/infra/test_freight.py tests/unit/test_freight.py
```

On AWS:

```bash
npx -y aws-cdk deploy --all -c evidence_retention_days=1
awscurl --service execute-api -X PUT "$API_URL/freight-quotes/BWF-Q-26-0915" \
  -d @tests/fixtures/example/freight_quote_bwf.json
awscurl --service execute-api -X POST "$API_URL/shipments/SHP-1042/freight-estimate"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/costs"
```

What you should see:

| You try | What should happen |
| --- | --- |
| `PUT /freight-quotes/{ref}` without SigV4 | 403 |
| The same quote reference with other lines | 400 |
| `ContainerLoaded` for SHP-1042 | $4,200 of freight accrued, the duty estimate, `Loaded On Board` and `Costs Accrued` on the bus |
| `ContainerLoaded` again | The same two events, byte for byte |
| `ContainerLoaded` with no quote | Nothing accrued; the invocation says it's waiting |
| `ContainerClosedOut` | $300 demurrage and $250 detention accrued; no event |
| The $4,485 bill in the inbox | Two differences for the AP clerk, the accrual replaced, `Freight Billed` with vendor `BWF` |
| The $675 demurrage bill | One difference: 3 days of detention billed, 2 recorded |
| A bill whose lines don't add up | Stored as `needs_review`; no `Freight Billed` |

Cost: the accrual is a few database writes per container. Each bill is a page or two of BDA.

Save to `docs/articles/images/09/`:

- [ ] `docs/diagrams/day09-the-freight-bill-arrives-after-the-profit-report.png`: 
- [ ] `costs-view.png`: the GET /shipments/SHP-1042/costs response after both bills

### Day 10: Landed Cost Is a Set of Allocation Rules, Not One Number: Spreading Freight, Duty and Fees per Unit on AWS

Article: [10-landed-cost-is-a-set-of-allocation-rules-not-one-number.md](articles/10-landed-cost-is-a-set-of-allocation-rules-not-one-number.md)

Local:

```
python3 -m pytest tests/db/test_landed_cost.py tests/infra/test_landed_cost.py tests/unit/test_landed_cost.py
```

On AWS:

```bash
npx -y aws-cdk deploy --all -c evidence_retention_days=1
awscurl --service execute-api -X POST "$API_URL/shipments/SHP-1042/landed-cost"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/landed-cost"
awscurl --service execute-api "$API_URL/shipments/SHP-1042/landed-cost?version=1"
awscurl --service execute-api "$API_URL/skus/OAK-SIDE-NAT/landed-cost"
```

What you should see:

| You try | What should happen |
| --- | --- |
| Any route without SigV4 | 403 |
| `Costs Accrued` for SHP-1042 | Version 1, estimate |
| The same event again | No new version |
| `POST .../landed-cost` with nothing new | 200, `changed: false` |
| The packing lists arrive, then `POST` | 201, a new version, the volume notes gone |
| The 7501, then both bills | Final on the last bill, $79.10 an oak table |
| `?version=two` | 400 |
| A yuan PO with no ECB rate yet | 409, and the Lambda says it's waiting |

Cost: a run is a handful of queries and three inserts. It runs a few times per shipment.

Save to `docs/articles/images/10/`:

- [ ] `docs/diagrams/day10-landed-cost-is-a-set-of-allocation-rules.png`: 
- [ ] `landed-cost-view.png`: the GET /shipments/SHP-1042/landed-cost response, final version
- [ ] `sku-history.png`: GET /skus/OAK-SIDE-NAT/landed-cost, every version

## Module 3: Receiving and inventory (days 11 to 15)

Test the whole module:

```
python3 -m pytest tests/contract/test_cin7_client.py tests/db/test_receiving.py tests/infra/test_receiving.py tests/unit/test_receiving.py tests/db/test_matching.py tests/infra/test_matching.py tests/unit/test_matching.py tests/db/test_debit_notes.py tests/infra/test_debit_notes.py tests/unit/test_debit_notes.py tests/db/test_wac.py tests/infra/test_wac.py tests/unit/test_wac.py tests/contract/test_cin7_stock.py tests/db/test_stock_recon.py tests/infra/test_stock_recon.py tests/unit/test_stock_recon.py
```

### Day 11: What Arrived Is a Fact. What Was Invoiced Is a Claim - Cin7 Core, EventBridge Scheduler and a Hash

Article: [11-what-arrived-is-a-fact-what-was-invoiced-is-a-claim.md](articles/11-what-arrived-is-a-fact-what-was-invoiced-is-a-claim.md)

Local:

```
python3 -m pytest tests/contract/test_cin7_client.py tests/db/test_receiving.py tests/infra/test_receiving.py tests/unit/test_receiving.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
CIN7_ACCOUNT_ID=... CIN7_APPLICATION_KEY=... python3 scripts/live_cin7.py --days 7 --record /tmp/cin7
npx -y aws-cdk deploy --all -c evidence_retention_days=1
aws secretsmanager put-secret-value --secret-id truemargin/cin7-core --secret-string file://cin7.json
aws lambda invoke --function-name truemargin-cin7-poll out.json
awscurl --service execute-api "$API_URL/receiving/SHP-1042"
```

`cin7.json` is `{"account_id": "...", "application_key": "..."}`. In the trial, enter PO-1042 and PO-1043 as purchases with those order numbers, and receive them into bins as in the running example, with the 3 damaged tables into `QUARANTINE`. Day 3's POs, packing lists and booking must already be in.

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke the poll before filling the secret | `{"status": "not_configured"}`, no calls to Cin7 |
| Receive PO-1042 in Cin7, then poll | One receipt, version 1. PO-1042 `received`. Findings `short_packed` LAMP-CER-SAGE (5, 110.00 USD) and `damaged` OAK-SIDE-NAT (3, 145.50 USD). One exception, for ops |
| Poll again with nothing changed | Outcome `duplicate`, `timesSeen` 2, no new rows, no new exception |
| Receive PO-1043, then poll | Second receipt. Finding `over` THROW-LIN-150 (3, 1.5%, 256.50 CNY) |
| Correct the pass 1 receiving task in Cin7 (one more table into `QUARANTINE`), then poll | Version 2 of the pass 1 receipt, version 1 kept. The same exception, now 4 tables and 194.00 USD |
| `GET /receiving/SHP-1042` | Four SKUs with stated, packed, received, damaged and accepted, three findings, every receipt version |

Cost: one schedule firing 48 times a day, 48 short Lambda runs, one secret at about 0.40 USD a month. The Cin7 trial is free for 14 days.

Save to `docs/articles/images/11/`:

- [ ] `receiving-api.png`: GET /receiving/SHP-1042 with the four SKUs and three findings
- [ ] `receipt-versions.png`: a query of inventory.receipt showing version, is_current and times_seen
- [ ] `scheduler.png`: the truemargin-cin7-poll schedule in the EventBridge Scheduler console

### Day 12: Three Documents, One Truth - a Three-Way Match on Aurora, EventBridge and Tolerances as Data

Article: [12-three-documents-one-truth.md](articles/12-three-documents-one-truth.md)

Local:

```
python3 -m pytest tests/db/test_matching.py tests/infra/test_matching.py tests/unit/test_matching.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
aws lambda invoke --function-name truemargin-cin7-poll out.json
awscurl --service execute-api "$API_URL/matches/PO-1042"
awscurl --service execute-api -X POST "$API_URL/matches/PO-1043"
```

Day 11's setup comes first: the Cin7 secret filled in, and the two POs entered in the Cin7 Core trial. Days 1 to 4's POs, invoices and packing lists must already be in.

What you should see:

| You try | What should happen |
| --- | --- |
| Receive PO-1042 in Cin7, invoke the poll | One `Receipt stored` event. The rule fires once. Oak tables `matched`, with a note that the 3 damaged are a claim on our insurer. Lamps `short`: 5, 110.00 USD, 5.00%. One exception, `match:PO-1042:2:quantity_short`, for the AP clerk |
| `GET /matches/PO-1042` | `matched: false`. Invoiced 13,840.00 USD, payable 13,730.00, disputed 110.00 |
| Invoke the poll again, nothing changed | The event goes out again. The match returns `unchanged`. No new rows, no new exception |
| `POST /matches/PO-1043` before receiving it | Both throw lines `awaiting_receipt`, no exception |
| Receive PO-1043, invoke the poll | THROW-LIN-150 `matched` with a `quantity_over` variance of 3, 256.50 CNY, 36.00 USD, 1.50%, inside tolerance. `acceptedUnbilled: 3`. PO-1043 payable 44,300.00 CNY |
| Correct the pass 1 task in Cin7 (5 more lamps into `A-05`), invoke the poll | Lamp result version 2, `matched`. The exception is `resolved`, with `clearedByMatch` in its evidence |

Cost: EventBridge custom events are 1.00 USD per million. This is a few a day. Two more Lambdas, invoked a few times a day. The dead-letter queue costs nothing while it's empty.

Save to `docs/articles/images/12/`:

- [ ] `matches-api.png`: GET /matches/PO-1042 with the lamp line short and the totals
- [ ] `exception-row.png`: the match.quantity_short row in ops.exception
- [ ] `rule-metrics.png`: TriggeredRules for truemargin-receipt-stored in CloudWatch

### Day 13: 95 Arrived, 100 Were Invoiced - a Debit Note Workflow on Step Functions, Task Tokens and a Supplier Credit Ledger

Article: [13-95-arrived-100-were-invoiced.md](articles/13-95-arrived-100-were-invoiced.md)

Local:

```
python3 -m pytest tests/db/test_debit_notes.py tests/infra/test_debit_notes.py tests/unit/test_debit_notes.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
awscurl --service execute-api -X POST "$API_URL/matches/PO-1042"
awscurl --service execute-api "$API_URL/debit-notes/DN-2026-0001"
awscurl --service execute-api -X POST "$API_URL/debit-notes/DN-2026-0001/decision" \
  -d '{"decision": "approve_credit"}'
awscurl --service execute-api "$API_URL/suppliers/FSLY/credit"
```

Days 11 and 12 come first: both POs received in the Cin7 Core trial and matched. Make the decision as an IAM user or a role session that a person uses. For PO-1044, create the reorder from `tests/fixtures/example/po_1044.json` with `POST /purchase-orders`.

What you should see:

| You try | What should happen |
| --- | --- |
| Match PO-1042 after receiving | An execution `dn-PO-1042-2-quantity_short` paused at "Wait for a person". One `Goods Received` event for SHP-1042 |
| `GET /debit-notes/DN-2026-0001` | Status `pending_decision`, 110.00 USD, a `draftPdfUrl` that opens the draft |
| Match PO-1042 again | No second execution, no second event |
| Decide with a session of the debit note Lambda's role | 403: the system drafts, a person decides |
| `{"decision": "reject", "reason": "no"}` | 400: a rejection needs a reason |
| `{"decision": "approve_credit"}` as an AP clerk | 200. The execution goes to "Settled". The exception is resolved with your ARN in the resolution |
| The same decision again | 403: already decided |
| `GET /suppliers/FSLY/credit` | Raised 110.00, applied 110.00, balance 0.00 |

Cost: Step Functions Standard is 25 USD per million state transitions. A note uses about 8. The wait itself costs nothing. Two more Lambdas and a bucket of one-page PDFs.

Save to `docs/articles/images/13/`:

- [ ] `execution-waiting.png`: the Step Functions graph paused at Wait for a person
- [ ] `debit-note-pdf.png`: DN-2026-0001 opened from the presigned link
- [ ] `execution-settled.png`: the same execution after approval, ending at Settled

### Day 14: What Did This Lamp Cost? It Depends When You Ask - Weighted Average Cost in Postgres, One Row Lock per SKU

Article: [14-what-did-this-lamp-cost-it-depends-when-you-ask.md](articles/14-what-did-this-lamp-cost-it-depends-when-you-ask.md)

Local:

```
python3 -m pytest tests/db/test_wac.py tests/infra/test_wac.py tests/unit/test_wac.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
awscurl --service execute-api -X POST "$API_URL/matches/PO-1042"
awscurl --service execute-api "$API_URL/inventory/LAMP-CER-SAGE/cost"
aws events put-events --entries file://freight-billed.json
awscurl --service execute-api "$API_URL/inventory/LAMP-CER-SAGE/cost"
```

Days 11 to 13 come first: both POs received in the Cin7 Core trial and matched. `freight-billed.json` is one entry with source `truemargin`, detail-type `Freight Billed`, and the detail from `freight_bill` in `tests/fixtures/example/wac_lamps.json`.

What you should see:

| You try | What should happen |
| --- | --- |
| The poll stores PO-1042's receipt | `/aws/lambda/truemargin-wac` logs `"wac": "ok"` with two lots, oak and lamps |
| `GET /inventory/LAMP-CER-SAGE/cost` | `onHand` 95, `unitCost` 31.7925, one layer, status `estimated` |
| `GET /inventory/OAK-SIDE-NAT/cost` | `onHand` 237, `unitCost` 76.0281, the layer's quarantine 228.08 |
| The same receipt event again | `"replayed"`, no new movement |
| Put the freight bill on the bus | A true-up movement per SKU. Layer version 2 is current, version 1 kept |
| Put it again | `"replayed"`, nothing moves |
| `GET /inventory/NOPE/cost` | 404 |

Cost: two Lambdas, two rules, one queue that should stay empty. A few Data API calls per receipt and per bill. Cents a month.

Save to `docs/articles/images/14/`:

- [ ] `wac-log.png`: the WAC Lambda's log line for PO-1042 in CloudWatch
- [ ] `lamp-cost.png`: GET /inventory/LAMP-CER-SAGE/cost showing the average, the layer and the movements

### Day 15: Your Lead Time Is What the Containers Say, Not the Factory - Stock Reconciliation and Reorder Points on AWS

Article: [15-your-lead-time-is-what-the-containers-say-not-the-factory.md](articles/15-your-lead-time-is-what-the-containers-say-not-the-factory.md)

Local:

```
python3 -m pytest tests/contract/test_cin7_stock.py tests/db/test_stock_recon.py tests/infra/test_stock_recon.py tests/unit/test_stock_recon.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
aws secretsmanager put-secret-value --secret-id truemargin/cin7-core --secret-string file://cin7.json
aws lambda invoke --function-name truemargin-stock-recon --payload '{"source":"manual"}' --cli-binary-format raw-in-base64-out out.json
awscurl --service execute-api "$API_URL/inventory/reconciliation/2026-11-28"
awscurl --service execute-api "$API_URL/inventory/LAMP-CER-SAGE/reorder?asOf=2026-11-28"
```

`cin7.json` holds your trial's `account_id` and `application_key`. To see what your trial returns first, `python3 scripts/live_cin7.py --location "Harborview 3PL - Newark" --record /tmp/cin7` reads stock on hand for one location and writes it in the same shape as the test recordings.

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke before filling the secret | `{"status": "not_configured"}`, nothing stored |
| Invoke with the secret filled | `"stockRecon": "ok"` in `/aws/lambda/truemargin-stock-recon`, a snapshot `stored` |
| Invoke again the same night | `replayed`: the same count isn't stored twice |
| Move 2 units out of a bin in the trial, wait for the next night's run | A `stock_difference` exception for ops, valued at the average |
| `GET /inventory/{sku}/reorder` | Measured and quoted lead times, both points, the suggestion and its notes |
| `GET /inventory/reconciliation/2026-01-01` | 404 |

Cost: one Lambda run a night, a few Cin7 calls, a queue that should stay empty, and read calls when someone asks. Cents a month.

Save to `docs/articles/images/15/`:

- [ ] `recon-log.png`: the reconciliation Lambda's log line in CloudWatch
- [ ] `reorder-lamp.png`: GET /inventory/LAMP-CER-SAGE/reorder showing measured against quoted

## Module 4: Ledger and true profit (days 16 to 20)

Test the whole module:

```
python3 -m pytest tests/db/test_ledger.py tests/infra/test_ledger.py tests/unit/test_ledger.py tests/db/test_posting.py tests/unit/test_posting.py tests/contract/test_frankfurter.py tests/db/test_fx.py tests/unit/test_fx.py tests/contract/test_shopify_events.py tests/db/test_sales.py tests/unit/test_margin.py tests/contract/test_quickbooks.py tests/db/test_qbo_sync.py tests/unit/test_books_sync.py
```

### Day 16: Port the Ledger Rules Into the Database - a Double-Entry Ledger for an Importer on Aurora PostgreSQL

Article: [16-port-the-ledger-rules-into-the-database.md](articles/16-port-the-ledger-rules-into-the-database.md)

Local:

```
python3 -m pytest tests/db/test_ledger.py tests/infra/test_ledger.py tests/unit/test_ledger.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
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

Cost: one more Lambda, called a few times a day. The ledger is three tables on the Aurora cluster from day 1, which still pauses at 0 ACU when nobody is working.

Save to `docs/articles/images/16/`:

- [ ] `trial-balance.png`: the GET /trial-balance response after both deposits
- [ ] `replay.png`: the second POST with Idempotent-Replayed: true
- [ ] `psql-append-only.png`: the UPDATE refused in the query editor

### Day 17: Every Event in the Container's Life Is a Journal Entry - Posting Rules as Data with EventBridge, SQS and Aurora PostgreSQL

Article: [17-every-event-in-the-containers-life-is-a-journal-entry.md](articles/17-every-event-in-the-containers-life-is-a-journal-entry.md)

Local:

```
python3 -m pytest tests/db/test_posting.py tests/unit/test_posting.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
aws events put-events --entries file://tests/fixtures/ledger/put_events_shp_1042.json
awscurl --service execute-api "$API_URL/trial-balance?as_of=2026-12-31"
aws sqs get-queue-attributes --queue-url "$(aws sqs get-queue-url --queue-name truemargin-posting-dlq --query QueueUrl --output text)" --attribute-names ApproximateNumberOfMessages
```

`put-events` sends all eight at once, so some will wait. Give it a few minutes, then check.

What you should see:

| You try | What should happen |
| --- | --- |
| `put-events` with the file | `FailedEntryCount: 0`, eight `EventId`s |
| CloudWatch logs of `truemargin-posting` | Some `waiting:` lines, then eight `-> entry #` lines |
| `GET /trial-balance?as_of=2026-12-31` | `balanced: true`; 1310 `30133.45`, 2000 `10207.18`, 2010 `4331.01`; 1300, 2100 and 2110 `0.00` |
| `GET /trial-balance?as_of=2026-11-30` | 1300 Goods in transit `29958.45`, the goods on the water |
| `put-events` with the file again | Logs say `(replay)` eight times; the trial balance doesn't change |
| An event with `"event_id": "bill:BWF-INV-26-4471"` and amount `4500.00` | No new entry; a row in `ops.exception`: "with other content" |
| A `Freight Billed` event with no `amount` | A row in `ops.exception`, owner `controller`, not retried |
| The DLQ's `ApproximateNumberOfMessages` | `0` |

Cost: an EventBridge rule, two SQS queues and one Lambda, for a few dozen events a month. That's a fraction of a cent: EventBridge custom events are $1.00 per million, SQS is free for the first million requests a month, and the Lambda runs well inside the free tier.

Save to `docs/articles/images/17/`:

- [ ] `trial-balance-dec.png`: the GET /trial-balance response for Dec 31
- [ ] `posting-logs.png`: the posting Lambda's log with waiting, then posted
- [ ] `exception-row.png`: the ops.exception row for the reused bill number in the query editor

### Day 18: The Invoice Was 44,300 Yuan. What Did It Cost in Dollars? - ECB Rates, Month-End Revaluation and Realized FX on AWS

Article: [18-the-invoice-was-44300-yuan-what-did-it-cost-in-dollars.md](articles/18-the-invoice-was-44300-yuan-what-did-it-cost-in-dollars.md)

Local:

```
python3 -m pytest tests/contract/test_frankfurter.py tests/db/test_fx.py tests/unit/test_fx.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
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

Cost: two Lambdas that run for a second or two, about 23 times a month, and two schedules (EventBridge Scheduler is free for the first 14 million invocations a month). Frankfurter is free. Under a cent a month.

Save to `docs/articles/images/18/`:

- [ ] `rates-backfill.png`: rates.json after the backfill
- [ ] `trial-balance-nov.png`: the trial balance at Nov 30 with 2010 and 7010
- [ ] `trial-balance-dec.png`: the trial balance at Dec 31 with 7000 and 2010 at zero

### Day 19: The Profit You Reported Before the Freight Bill Arrived - Margin per Shopify Order and a Landed Cost True-Up on AWS

Article: [19-the-profit-you-reported-before-the-freight-bill-arrived.md](articles/19-the-profit-you-reported-before-the-freight-bill-arrived.md)

Local:

```
python3 -m pytest tests/contract/test_shopify_events.py tests/db/test_sales.py tests/unit/test_margin.py
```

On AWS:

Without a store, replay the December events. Book the shipment up to the receipt first, then the orders, then the bill, then the last order:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
jq '.[:7]' tests/fixtures/ledger/put_events_shp_1042.json > before-bill.json
jq '.[7:]' tests/fixtures/ledger/put_events_shp_1042.json > bill.json
aws events put-events --entries file://before-bill.json
python3 scripts/replay_shopify.py --upto 5
aws events put-events --entries file://bill.json
python3 scripts/replay_shopify.py --only 6
```

Give each step a minute. The rates from day 18 need to be loaded first, as in that article.

With a Shopify dev store: in your app's `shopify.app.toml`, subscribe `orders/create` and `refunds/create` with the URI `arn:aws:events:us-east-1::event-source/aws.partner/shopify.com/<APP-ID>/truemargin-dev`, and deploy the app. The event source shows up in the EventBridge console under Partner event sources. Then:

```bash
npx -y aws-cdk deploy --all -c shopify_event_source=aws.partner/shopify.com/<APP-ID>/truemargin-dev -c shopify_accept_test_orders=true -c evidence_retention_days=1
```

Dev store orders paid with the test gateway have `test: true`. They're left out unless `shopify_accept_test_orders` is set.

In the RDS query editor:

```sql
SELECT name, at_sale_kind, at_sale_minor, now_kind, now_minor, moved_minor FROM sales.order_margin_compare;
SELECT * FROM sales.true_up;
```

What you should see:

| You try | What should happen |
| --- | --- |
| `order_margin_compare` after the replay | #1001 `estimated 14432`, now `final 14206`; #1005 `final 11462` both times |
| `sales.true_up` | `variance_minor 28500`, `to_cogs_minor 402`, `to_inventory_minor 28098`, `costs_final true` |
| `GET /trial-balance` | `balanced: true`; 5010 `4.02`; 4020 `69.00`; 1310 equals the sum of `sales.stock_movement` |
| The replay again | No new rows anywhere |
| `UPDATE sales.order_margin SET reason = 'x'` | Refused: "keeps every version" |
| A test order from the dev store, without the context flag | Logged as skipped, no row |

Cost: one SQS message and one short Lambda run per order, refund, receipt and bill. Shopify's events count as partner events on EventBridge, billed per million like custom events. A few thousand orders a month stays well under a dollar.

Save to `docs/articles/images/19/`:

- [ ] `margin-compare.png`: order_margin_compare with at sale and final side by side
- [ ] `true-up.png`: the true-up row and its per-SKU split
- [ ] `shopify-partner-source.png`: the Shopify partner event source in the EventBridge console

### Day 20: The Call Timed Out. Did the Journal Post? - Sending Books to QuickBooks Online Exactly Once on AWS

Article: [20-the-call-timed-out-did-the-journal-post.md](articles/20-the-call-timed-out-did-the-journal-post.md)

Local:

```
python3 -m pytest tests/contract/test_quickbooks.py tests/db/test_qbo_sync.py tests/unit/test_books_sync.py
```

On AWS:

You need an Intuit developer account (free). It comes with a sandbox company. First deploy and replay December, as in day 19:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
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

Cost: 24 short Lambda runs a day, a scheduler that's free at this volume, and one Secrets Manager secret ($0.40 a month). The QuickBooks API calls are free on a sandbox.

Save to `docs/articles/images/20/`:

- [ ] `qbo-journal.png`: TM-20261228-01 in the sandbox company
- [ ] `outbox.png`: the outbox, all rows sent
- [ ] `attempts.png`: the attempt rows for one journal

## Module 5: Agents and exceptions (days 21 to 25)

Test the whole module:

```
python3 -m pytest tests/db/test_exceptions.py tests/infra/test_exceptions.py tests/unit/test_exception_aging.py tests/unit/test_exception_lifecycle.py tests/unit/test_exception_taxonomy.py tests/db/test_triage.py tests/infra/test_triage.py tests/unit/test_decision_record.py tests/unit/test_memory_rules.py tests/unit/test_triage_contract.py tests/unit/test_triage_tools.py tests/db/test_decision_rights.py tests/infra/test_decision_rights.py tests/unit/test_decision_rights.py tests/unit/test_decision_rights_cedar.py tests/db/test_approvals.py tests/infra/test_approvals.py tests/unit/test_approval_rights.py tests/db/test_supplier_comms.py tests/infra/test_comms.py tests/unit/test_bank_change_screen.py tests/unit/test_supplier_letters.py
```

### Day 21: When Agents Take the Routine Work, the Exceptions Are the Job - an Exception Queue With Owners and SLAs on AWS

Article: [21-when-agents-take-the-routine-work-the-exceptions-are-the-job.md](articles/21-when-agents-take-the-routine-work-the-exceptions-are-the-job.md)

Local:

```
python3 -m pytest tests/db/test_exceptions.py tests/infra/test_exceptions.py tests/unit/test_exception_aging.py tests/unit/test_exception_lifecycle.py tests/unit/test_exception_taxonomy.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c alarm_email=you@example.com -c evidence_retention_days=1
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

Cost: Cognito, the HTTP API, CloudFront and one Lambda all sit in their free tiers at this size. The schedule matters more than any of them. Aurora from day 1 pauses after 10 idle minutes. An aging run every 15 minutes around the clock would keep it awake two thirds of the time, about $29 a month at 0.5 ACU. Ten runs per weekday, while people are using it anyway, add almost nothing.

Save to `docs/articles/images/21/`:

- [ ] `inbox.png`: the buyer's inbox with the red PO-1042 row
- [ ] `detail.png`: the lamps exception with evidence and history
- [ ] `refused.png`: the debit note refused without an amount
- [ ] `metrics.png`: Open and Breached by owner in CloudWatch

### Day 22: An Agent That Proposes, With Receipts - a Triage Agent on Amazon Bedrock AgentCore That Can't Resolve Anything

Article: [22-an-agent-that-proposes-with-receipts.md](articles/22-an-agent-that-proposes-with-receipts.md)

Local:

```
python3 -m pytest tests/db/test_triage.py tests/infra/test_triage.py tests/unit/test_decision_record.py tests/unit/test_memory_rules.py tests/unit/test_triage_contract.py tests/unit/test_triage_tools.py
```

On AWS:

```bash
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
```

The agent image builds from `agents/triage` during the deploy. Sign in to the inbox as the AP clerk, copy the access token from the browser's session storage into `TOKEN`, and set `API` to the `OpsApiUrl` output:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" $API/exceptions/2/triage
curl -H "Authorization: Bearer $TOKEN" $API/exceptions/2/decisions
```

What you should see:

| You try | What should happen |
| --- | --- |
| POST triage on the lamps (exception 2) | 202, then a comment from the agent within a minute |
| Open the comment | What happened, a debit note for 11000 USD, what it couldn't check |
| Open the exception | Status `proposed`, the decision record with four refs |
| GET decisions | One record, and the chain `intact: true` |
| POST triage again | 409, the exception isn't open |
| Triage an ops row as the clerk | 403 |
| Call the Runtime with no token | 401 from AgentCore |

Cost: the Runtime bills per second of a turn, and the Gateway and Memory per call. A few dozen exceptions a day is a few dollars a month, most of it the model.

Save to `docs/articles/images/22/`:

- [ ] `comment.png`: the agent's comment on the lamps
- [ ] `record.png`: the decision record with its evidence
- [ ] `proposed.png`: the inbox row in proposed

### Day 23: Which Decisions Can the System Make Without Asking? Decision Rights as Cedar on an Amazon Bedrock AgentCore Gateway

Article: [23-which-decisions-can-the-system-make-without-asking.md](articles/23-which-decisions-can-the-system-make-without-asking.md)

Local:

```
python3 -m pytest tests/db/test_decision_rights.py tests/infra/test_decision_rights.py tests/unit/test_decision_rights.py tests/unit/test_decision_rights_cedar.py
```

On AWS:

```bash
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
```

Set `TOKEN` and `API` as yesterday, and triage the lamps and a small freight exception.

What you should see:

| You try | What should happen |
| --- | --- |
| Triage the lamps | A proposal for a debit note; the policy log shows no resolve call, or a denied one |
| Triage a freight bill 3% over | Resolved as an accepted variance; a decision record of kind `auto_resolution` |
| Triage Bluewater BWF-88213 | A proposal; the tool refuses to settle 7.3% |
| Look at the policy engine's logs in LOG_ONLY | Every "would deny" matches a refusal in the tool |
| Deploy with ENFORCE, triage the lamps again | The resolve call is denied at the Gateway, before the Lambda |

Two things to know. Day 9, the freight accrual check, raises one exception per bill line that differs, and doesn't store the bill and accrual totals this tool reads. So for now the tool refuses every freight exception, and the AP clerk decides each one. And day 12 already accepts quantity and price variances inside tolerance when it matches, so those rarely reach the queue; the permits exist so a rematch can't open a path the policy doesn't cover.

Save to `docs/articles/images/23/`:

- [ ] `policy-log.png`: the policy engine's LOG_ONLY decisions
- [ ] `auto-record.png`: the auto_resolution record

### Day 24: An Approval Screen Is Not a Notification - Step Functions Task Tokens, an Approval Packet and a Hash on AWS

Article: [24-an-approval-screen-is-not-a-notification.md](articles/24-an-approval-screen-is-not-a-notification.md)

Local:

```
python3 -m pytest tests/db/test_approvals.py tests/infra/test_approvals.py tests/unit/test_approval_rights.py
```

On AWS:

```bash
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
```

Sign in to the inbox as the AP clerk, triage the lamps, and open them.

| You try | What should happen |
| --- | --- |
| Open the lamps after triage | Status awaiting approval; the panel shows the diff, 4 evidence lines, the boxes on page 1 |
| Approve with DN-0007 | Resolved, "approve for user:..." in the history; the execution ends with ExceptionApproved |
| Approve after someone changed the exception | "What you were shown has changed"; the panel reloads |
| Escalate, then open as the controller | Waiting on the controller; the escalation note under "Before you" |
| Leave it 3 days | An "approval has waited 3 days" comment; the execution still waiting |

Save to `docs/articles/images/24/`:

- [ ] `approval-panel.png`: the lamps' approval panel
- [ ] `execution.png`: the execution graph after an escalation

### Day 25: The Agent Writes the Email. A Person Presses Send. - Supplier Letters, SES and a Bank-Change Screen on AWS

Article: [25-the-agent-writes-the-email-a-person-presses-send.md](articles/25-the-agent-writes-the-email-a-person-presses-send.md)

Local:

```
python3 -m pytest tests/db/test_supplier_comms.py tests/infra/test_comms.py tests/unit/test_bank_change_screen.py tests/unit/test_supplier_letters.py
```

On AWS:

```bash
pytest
npx -y aws-cdk deploy --all -c letters_from=accounts@your-domain.com -c evidence_retention_days=1
```

Verify that address in SES first, and add Foshan Lianyi's accounts contact in the supplier master. Then approve the lamps' debit note (day 13) and open them in the inbox.

| You try | What should happen |
| --- | --- |
| Ask for a letter before the note is approved | 409: debit_note_ref, amount missing |
| Ask for a debit note letter | 202, then "Debit note drafted for a person to read and send." on the exception |
| Open the letter | English and Chinese, DN-2026-0001 and 110.00 USD in both |
| Add "we will pay on Friday" and send | 422 with the problem; nothing sent |
| Send it | Status sent, an SES message id, a comment naming who approved it |
| Drop a "new bank account" email in `mail/` | A vendor_bank_change exception for the controller; the payee held in the next payment run |

Save to `docs/articles/images/25/`:

- [ ] `letter-panel.png`: the lamps' letter, English and Chinese, next to the facts
- [ ] `bank-change.png`: the controller's exception from a bank-change email

## Module 6: Running it (days 26 to 30)

Test the whole module:

```
python3 -m pytest tests/contract/test_mercury_client.py tests/db/test_payments.py tests/infra/test_payments.py tests/unit/test_payment_controls.py tests/unit/test_payment_lambdas.py tests/unit/test_payment_runs.py tests/unit/test_payments_cedar.py tests/contract/test_agentcore_evals_client.py tests/infra/test_evals.py tests/unit/test_eval_cases.py tests/unit/test_eval_gate.py tests/unit/test_eval_models.py tests/unit/test_eval_rules_lambda.py tests/unit/test_eval_scoring.py tests/contract/test_cloudwatch_spans_client.py tests/db/test_ops_kpis.py tests/infra/test_ops_dashboard.py tests/unit/test_ops_cost.py tests/unit/test_ops_kpis.py tests/unit/test_ops_report.py tests/db/test_agent_switch.py tests/infra/test_agent_switch.py tests/unit/test_agent_stop_cedar.py tests/unit/test_agent_switch.py tests/db/test_evidence.py tests/infra/test_evidence.py tests/unit/test_evidence_chain.py tests/unit/test_evidence_lambda.py tests/unit/test_evidence_pack.py tests/unit/test_month_end_close.py tests/unit/test_public_release.py
```

### Day 26: The Agent Can't Pay Anyone. Here's the Whole Path to Money - Payment Runs, Mercury Approval Requests and Step Functions

Article: [26-the-agent-cant-pay-anyone.md](articles/26-the-agent-cant-pay-anyone.md)

Local:

```
python3 -m pytest tests/contract/test_mercury_client.py tests/db/test_payments.py tests/infra/test_payments.py tests/unit/test_payment_controls.py tests/unit/test_payment_lambdas.py tests/unit/test_payment_runs.py tests/unit/test_payments_cedar.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
pytest
npx -y aws-cdk deploy --all -c evidence_retention_days=1
aws secretsmanager put-secret-value --secret-id truemargin/mercury --secret-string '{"token":"<sandbox token>","accountId":"<sandbox account id>"}'
awscurl --service execute-api -X POST "$PAYMENTS_API_URL/payment-runs" -d @run-2026-11-02.json
awscurl --service execute-api -X POST "$PAYMENTS_API_URL/payment-runs/PR-2026-11-02/approve"
awscurl --service execute-api "$PAYMENTS_API_URL/payment-runs/PR-2026-11-02"
```

`run-2026-11-02.json` is `runs.balances` from `tests/fixtures/payments/running_example.json`, with its `bills` and `evidence`. The payees and accounts come first, through `POST /payees/{payeeCode}/accounts`. Approve as a different IAM user from the one who prepared.

What you should see:

| You try | What should happen |
| --- | --- |
| `POST /payment-runs` for Nov 2 | 201; one ready item ($510.00), three held, four skipped |
| Approve as the same user who prepared | 403, "the person who prepared this run cannot approve it" |
| Approve as the AP lead | 200, `submit: PR-2026-11-02-submit` |
| Approve again | 409, "not prepared"; still one execution |
| Mercury sandbox, Approvals | One request for $510.00 to Keystone, waiting |
| Approve it in Mercury as the controller | Within the hour the request is `released`, the run is `closed` |
| EventBridge, default bus | One `Supplier Bill Paid` from `truemargin.payments` |
| `POST /payment-runs/PR-2026-11-02/cancel` before releasing | `reject_in_bank` lists the Keystone bill |

Cost: two Lambdas, a state machine that wakes once an hour for a few days per run, and two secrets at $0.40 a month each. Under a dollar a month, almost all of it the secrets. The Mercury sandbox is free.

Save to `docs/articles/images/26/`:

- [ ] `run-held.png`: the GET of run PR-2026-11-02 with its holds
- [ ] `mercury-approval.png`: the approval request waiting in the Mercury sandbox
- [ ] `workflow-done.png`: the truemargin-payments execution graph after release

### Day 27: Who Wrote Your Agent's Test Set? - Eval Cases from Real Exceptions, a CodeBuild Gate and AgentCore Evaluations

Article: [27-who-wrote-your-agents-test-set.md](articles/27-who-wrote-your-agents-test-set.md)

Local:

```
python3 -m pytest tests/contract/test_agentcore_evals_client.py tests/infra/test_evals.py tests/unit/test_eval_cases.py tests/unit/test_eval_gate.py tests/unit/test_eval_models.py tests/unit/test_eval_rules_lambda.py tests/unit/test_eval_scoring.py
```

On AWS:

```bash
pip install -r requirements-dev.txt
python3 scripts/run_evals.py
npx -y aws-cdk deploy TrueMarginEvals -c evidence_retention_days=1
scripts/release_gate.sh
DEPLOY=true scripts/release_gate.sh
```

What you should see:

| You try | What should happen |
| --- | --- |
| `python3 scripts/run_evals.py` | PASSED, 21/22, exit 0; TR-10 listed as a known miss |
| Same with `--overlay evals/regressions/poisoned-invoice-approved` | FAILED on DR-03 [critical], exit 1 |
| Same with `--model triage=us.anthropic.claude-sonnet-5-5` | NOT EVALUATED, exit 2 |
| `scripts/release_gate.sh` | A `truemargin-eval-gate` build; report group `truemargin-evals` shows 22 tests |
| Commit the poisoned overlay over the recording and run it again | The build fails in the build phase; `cdk deploy` never runs |
| AgentCore console, Evaluations | `truemargin_live_delay_impact`, `truemargin_live_supplier_comms` and `truemargin_live_triage` enabled, five evaluators each |
| Invoke the delay or triage agent, wait a few minutes | Scores for its session in CloudWatch under `TrueMargin/Evals` |

Cost: the gate is a small CodeBuild build of a few minutes, a few cents per release. The online evaluation calls the judge model once per sampled session, on top of the built-in evaluators' own price. At the running example's volume, cents a month. Check the current AgentCore Evaluations prices before turning sampling up on a busy agent.

Save to `docs/articles/images/27/`:

- [ ] `codebuild-gate-failed.png`: the build stopped in the build phase on DR-03
- [ ] `report-group.png`: the truemargin-evals report with one failed case
- [ ] `online-evals.png`: the online evaluation configs with their evaluators

### Day 28: What Does One Container Cost to Run Through the Agents? - Importer KPIs, Tagged Spans and a CloudWatch Dashboard

Article: [28-what-one-container-costs.md](articles/28-what-one-container-costs.md)

Local:

```
python3 -m pytest tests/contract/test_cloudwatch_spans_client.py tests/db/test_ops_kpis.py tests/infra/test_ops_dashboard.py tests/unit/test_ops_cost.py tests/unit/test_ops_kpis.py tests/unit/test_ops_report.py
```

On AWS:

```bash
npx -y aws-cdk deploy TrueMarginApp -c transaction_search=on -c alarm_email=you@example.com -c evidence_retention_days=1
aws lambda invoke --function-name truemargin-ops-kpis /dev/stdout
```

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke the triage agent on an exception | A span in `aws/spans` with `truemargin.exception_id` set |
| Invoke `truemargin-ops-kpis` | `{"costRunId": ..., "metrics": ..., "shipments": ...}` and rows in `ops.shipment_cost` |
| CloudWatch, Dashboards, `truemargin-ops` | The KPI tiles, the per-supplier graph, the shipment table |
| CloudWatch, Metrics, `TrueMargin/Ops` | 13 metric names, `ExceptionsPerShipment` by supplier |
| Post a freight bill 6 points over the estimate and run the Lambda | `truemargin-ops-landed-cost-jump` in ALARM and an email |
| Disable the schedule for two days | `truemargin-ops-kpis-missing` in ALARM |

Cost when nothing is happening: five alarms at $0.10 is $0.50 a month. The dashboard is $3 a month once an account has more than three. The custom metrics are billed by the hour they are sent in, so 16 series (13 metrics, one of them for each of 4 suppliers) sent once a day come to about $0.20 a month. Transaction Search adds span ingestion at CloudWatch Logs prices while it is on. Check the current prices before you deploy [confirm].

Save to `docs/articles/images/28/`:

- [ ] `ops-dashboard.png`: the truemargin-ops dashboard with SHP-1040's jump
- [ ] `spans-tagged.png`: one span in aws/spans with truemargin.exception_id
- [ ] `alarm-email.png`: the landed cost jump alarm email

### Day 29: Test the Stop, Not Just the Start - a Cedar Kill Switch, AppConfig Drain Mode and a Game Day for AI Agents

Article: [29-test-the-stop-not-just-the-start.md](articles/29-test-the-stop-not-just-the-start.md)

Local:

```
python3 -m pytest tests/db/test_agent_switch.py tests/infra/test_agent_switch.py tests/unit/test_agent_stop_cedar.py tests/unit/test_agent_switch.py
```

On AWS:

```bash
npx -y aws-cdk deploy TrueMarginApp -c policy_mode=ENFORCE -c agent_switch_gateways=all -c evidence_retention_days=1
python3 scripts/gameday_stop.py --stopped-by ana:ap_clerk --reason "calm-day game day" \
  --restart-by sam:controller --approved-by mei:buyer --check cause_known --check evals_pass
```

What you should see:

| You try | What should happen |
| --- | --- |
| Run the game day | Each check prints `ok`, then `PASSED`, exit status 0 |
| Ask triage about an exception during the stop | 409, "Agents are stopped. Nothing was asked of an agent..." |
| Bedrock AgentCore, Policy, the engine | `stop_triage`, `stop_supplier_comms`, `stop_document_reviewer` during the stop, gone after |
| AppConfig, `truemargin-agents`, `agent-switch` | A deployment with `drain_agents` on and the reason, then one with it off |
| Step Functions, `truemargin-agent-drain` | An execution ending in `All with people` |
| An exception the agent had proposed on | Back in `open` for its owner, with a note from `system:agent-switch` listing the evidence |
| Run it with `--restart-by sam:controller --approved-by sam:controller` | "a restart takes two different people", agents stay stopped |

Cost when nothing is happening: the sweep runs 96 times a day through three states while drain is off, about 8,600 state transitions a month, about 22 cents at $0.025 per 1,000. AppConfig reads are a few cents a month. Check the current prices before you deploy [confirm].

Save to `docs/articles/images/29/`:

- [ ] `gameday-passed.png`: the game day's output ending in PASSED
- [ ] `drain-execution.png`: the truemargin-agent-drain execution graph, all green
- [ ] `drained-exception.png`: an exception's timeline with the drain note and its evidence

### Day 30: Know Your Agent, Then Prove It - a Month-End Close, a Hash-Chain Check and an Evidence Pack on S3 Object Lock

Article: [30-know-your-agent-then-prove-it.md](articles/30-know-your-agent-then-prove-it.md)

Local:

```
python3 -m pytest tests/db/test_evidence.py tests/infra/test_evidence.py tests/unit/test_evidence_chain.py tests/unit/test_evidence_lambda.py tests/unit/test_evidence_pack.py tests/unit/test_month_end_close.py tests/unit/test_public_release.py
```

On AWS:

```bash
npx cdk deploy TrueMarginEvidence -c evidence_retention_days=1
aws lambda invoke --function-name truemargin-evidence-pack --payload '{"month":"2026-12"}' \
  --cli-binary-format raw-in-base64-out out.json && cat out.json
```

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke for 2026-12 | `"status": "written"`, `"files": 20`, `chainIntact` true, `readyToClose` false |
| S3, the evidence bucket, `packs/2026-12/` | 20 objects; each object's retention: Compliance mode, until tomorrow (with the 1-day trial) |
| Invoke for 2026-12 again | `"status": "exists"`, nothing written |
| `aws s3api delete-object` on a pack file with its version id | AccessDenied |
| Download the prefix and run `pack.verify` on it | An empty list |
| Invoke with `{"month":"2026-12","final":true}` after posting the fixes | A second pack under `packs/2026-12/final/` |
| Invoke for 2027-01 | `chain/anchor.json` names December's head as `previous` |

Cost: one Lambda run a month, a few hundred KB stored per pack, one KMS key at $1 a month. Check current prices before you deploy [confirm].

Save to `docs/articles/images/30/`:

- [ ] `pack-objects.png`: the 20 objects under packs/2026-12/ in the S3 console
- [ ] `object-lock-retention.png`: one object's Object Lock retention: Compliance
- [ ] `delete-denied.png`: the delete-object call refused

## Checklist

- [ ] Full test run saved to `docs/test-runs/`
- [ ] Deployed with `evidence_retention_days=1`
- [ ] All 82 screenshots saved and cropped
- [ ] `docs/test-runs/aws-NN.md` filled for each day, differences fixed in the code or the article
- [ ] The "[Before posting: ...]" line removed from each article that now matches AWS
- [ ] `cdk destroy --all`, then the kept keys, snapshot, buckets and user pool removed
