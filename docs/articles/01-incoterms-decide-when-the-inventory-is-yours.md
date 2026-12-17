# Incoterms Decide When the Inventory Is Yours - an Importer's Back Office on Aurora Serverless v2

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 1, check the "What you should see" table against what you get, and take the screenshots marked Image.]

A furniture importer in New Jersey owns a container of oak side tables while it is still at sea, somewhere south of Japan. Nobody in the company has seen the tables. The tables are on the balance sheet anyway.

Three letters on the purchase order decided that: FOB.

This is day 1 of TrueMargin, a 30-day build of an importer's back office on AWS, from the factory invoice to the real profit on each Shopify order. Each day pairs one piece of trade or accounting knowledge with one AWS build. Day 1 is the paperwork and the database underneath it.

## The business

Oakline Home Co. sells home furnishings on Shopify and imports two containers a month from China. All the names here are made up.

- PO-1042 to Foshan Lianyi Furniture, invoiced in US dollars: 240 oak side tables at $48.50 and 100 ceramic lamps at $22.00. Total $13,840.00.
- PO-1043 to Dongguan Brightway Textiles, invoiced in yuan: 600 linen throws. Total CNY 44,300.00.
- Both factories deliver to the forwarder's warehouse in Yantian, which packs them into one 40-foot high cube container for Newark.
- Payment: 30% deposit by bank wire when the factory confirms, 70% against a copy of the bill of lading.

That one shipment runs through all 30 days. (Later, 95 lamps arrive instead of 100, and the last freight bill lands three weeks after the first orders shipped.)

## The paper trail

An import moves on five documents, and each one has a job:

| Document | Who sends it | What it settles |
| --- | --- | --- |
| Purchase order | Importer | What, how many, what price, which Incoterm, how payment works |
| Proforma invoice | Factory | The factory's acceptance, and the deposit request |
| Commercial invoice | Factory | What is being sold and for how much. Customs values the goods from it |
| Packing list | Factory | Cartons, weights and volume. What is physically in the box |
| Bill of lading | Carrier | Proof the goods were loaded, and title document for the cargo |

The 70% balance is paid "against B/L copy" because the bill of lading proves the goods are on the ship. Until then the factory has only a deposit.

## What Incoterms are

Incoterms 2020 are eleven three-letter rules published by the International Chamber of Commerce. Each one answers two questions between a seller and a buyer: who pays for which part of the journey, and at which point the risk of loss moves from the seller to the buyer.

The ones an importer meets most:

| Rule | Seller pays up to | Risk passes when | Importer pays |
| --- | --- | --- | --- |
| EXW Ex Works | Nothing beyond packing | Goods are available at the factory | Everything, even Chinese export clearance |
| FCA Free Carrier | Handing goods to your carrier | Handed to the carrier | Main freight onward |
| FOB Free On Board | Goods loaded on the ship | Goods are on board | Ocean freight, insurance, US costs |
| CIF Cost, Insurance and Freight | Freight and minimum insurance to the US port | Goods are on board (in China) | US costs |
| DAP Delivered At Place | Delivery to your door | Arrived, ready to unload | Duty and unloading |
| DDP Delivered Duty Paid | Everything, US duty included | Arrived, ready to unload | Unloading |

Two things in that table surprise people.

**CIF moves the risk in China.** The seller pays the freight and the insurance, but if the ship sinks, it's the buyer's loss (and the buyer's insurance claim). C rules have two critical points: where the cost stops and where the risk passes.

**FOB is not ideal for containers.** Under FOB the risk passes when the goods are on board. But a container is handed to the terminal days before it's loaded. ICC suggests FCA for containers so the risk point matches the handover. Most Chinese factories still quote FOB, so TrueMargin accepts it and adds a warning to the PO.

## Incoterms don't decide ownership

This is the part that matters for the books. Incoterms cover cost and risk. They say nothing about title. Who owns the goods is whatever the sales contract says.

Oakline's PO says "title passes to buyer with risk". So under FOB, the tables become Oakline's inventory when they are loaded on board in Yantian. From that moment they are "goods in transit" on Oakline's balance sheet, and the 70% balance becomes a real liability. Day 17 posts exactly that entry.

A different clause gives a different answer from the same Incoterm. If the factory keeps title until it is paid in full, the goods become Oakline's when the balance is paid. TrueMargin models title as its own setting on the PO, not as a property of the Incoterm.

## What I built

The domain rules first, with no AWS in them:

- `truemargin/incoterms.py`: all eleven rules as data. Who pays each of nine costs along the journey, where risk passes, which insurance cover CIF and CIP require, when the goods go on the books, and which costs US customs leaves out of the dutiable value.
- `truemargin/money.py`: money as integer minor units with a currency code. No floats anywhere.
- `truemargin/purchasing.py`: purchase orders, validated before anything is stored.

Then the AWS part: a database that costs nothing when nobody uses it, and an API to create and read a PO.

![TrueMargin day 1](../diagrams/day01-database-that-sleeps-and-a-po-api.png)

```
Buyer's script (SigV4)
  -> API Gateway HTTP API         IAM auth only
  -> PO API Lambda                validates Incoterm, totals, 30/70 terms
  -> RDS Data API                 HTTPS + IAM, one transaction
  -> Aurora PostgreSQL            Serverless v2, 0 to 4 ACU, pauses when idle
```

## Why it matters

Most small importers keep POs in a spreadsheet and find out at month-end that a deposit was calculated on an old total. Here a PO whose lines don't add up, or whose deposit and balance lose a cent, can't be stored at all. The database refuses it at commit.

The cost side matters as much. Two containers a month is a few hundred database requests. A database that runs all month for that is wasted money.

## How it works (follow the numbers)

1. Deploying the stack runs a CloudFormation custom resource that calls the migrator Lambda.
2. The migrator applies `V001__master.sql` and `V002__purchasing.sql` through the Data API, each in its own transaction, and records a checksum for each file.
3. The buyer's script posts PO-1042, signed with SigV4. The HTTP API only accepts IAM-signed calls.
4. The Lambda parses and validates it: a known Incoterm with a named place, positive quantities, all lines in the PO currency, terms adding up to 100%.
5. It stores header, lines and instalments in one Data API transaction. At commit, deferred triggers check that everything adds up.
6. The factory gets the PO as a PDF. `scripts/make_documents.py` generates it from the same data.

## The key code

The Incoterms are data, not if-statements:

```python
Term("FOB", "Free On Board", "F", True, Event.LOADED_ON_BOARD, _payer(
    main_carriage=B)),
Term("CIF", "Cost, Insurance and Freight", "C", True, Event.LOADED_ON_BOARD, _payer(
    insurance=S), insurance_cover="Institute Cargo Clauses (C), 110% of invoice value"),
```

So the question "what does the importer pay on top of the invoice?" is one line:

```python
>>> incoterms.buyer_costs("FOB")
[MAIN_CARRIAGE, DESTINATION_UNLOADING, IMPORT_CLEARANCE, DESTINATION_DELIVERY]
```

That list is where landed cost starts (day 10).

The book date follows the contract, not the Incoterm:

```python
def on_books_at(code: str, title: TitleTransfer = TitleTransfer.WITH_RISK) -> Event:
    if title is TitleTransfer.WITH_RISK:
        return get(code).risk_passes
    if title is TitleTransfer.ON_RECEIPT:
        return Event.RECEIVED_AT_WAREHOUSE
    return Event.BALANCE_PAID
```

Splitting 30/70 so not a cent is lost uses largest remainder, the same method later used to spread freight across units:

```python
floors = [whole * w // total_w for w in weights]
remainders = [whole * w % total_w for w in weights]
left = whole - sum(floors)
for i in sorted(range(len(weights)), key=lambda i: (-remainders[i], i))[:left]:
    floors[i] += 1
```

And the database check, a constraint trigger that runs at commit, after all the rows are in:

```sql
IF v_lines <> v_total THEN
    RAISE EXCEPTION 'purchase order %: lines add up to % but the total is %', v_po, v_lines, v_total
        USING ERRCODE = 'check_violation';
END IF;
...
CREATE CONSTRAINT TRIGGER po_totals_on_line
    AFTER INSERT OR UPDATE OR DELETE ON purchasing.po_line
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION purchasing.check_po_totals();
```

`DEFERRABLE INITIALLY DEFERRED` is the trick: the check waits until the whole PO is written, so the header can be inserted before its lines.

## A database that sleeps

Aurora Serverless v2 can now scale to 0 ACU and pause. In CDK:

```python
self.cluster = rds.DatabaseCluster(
    self, "Aurora",
    engine=rds.DatabaseClusterEngine.aurora_postgres(version=rds.AuroraPostgresEngineVersion.VER_16_6),
    writer=rds.ClusterInstance.serverless_v2("writer"),
    serverless_v2_min_capacity=0,
    serverless_v2_max_capacity=4,
    serverless_v2_auto_pause_duration=Duration.minutes(10),
    enable_data_api=True,
    ...
)
```

The catch: the first query after a pause waits while the cluster resumes, and the Data API answers `DatabaseResumingException` in the meantime. The executor waits and retries:

```python
code = e.response.get("Error", {}).get("Code", "")
if code in self.RESUME_ERRORS and attempt + 1 < self.resume_tries:
    self._sleep(self.resume_wait_s)
    continue
```

The VPC has isolated subnets only. No NAT gateway, no internet gateway. The Lambdas stay outside the VPC and use the Data API, so nothing needs a route out.

## The gotcha: a dependency cycle

`cluster.grant_data_api_access(fn)` looks like the obvious call. With a customer managed KMS key on the secret, it also adds the Lambda's role to the key policy. The key lives in the data stack, the role in the app stack, and CDK refuses: each stack now depends on the other.

The fix is to write the grant as identity policies in the app stack. The key policy already lets IAM policies in the account use the key, and `kms:ViaService` keeps the decrypt to Secrets Manager calls:

```python
fn.add_to_role_policy(iam.PolicyStatement(
    actions=["kms:Decrypt"], resources=[data.key.key_arn],
    conditions={"StringEquals": {"kms:ViaService": f"secretsmanager.{Stack.of(fn).region}.amazonaws.com"}}))
```

A synth test checks that the PO Lambda can do exactly eight things: five Data API actions, two Secrets Manager reads and that one decrypt.

## Testing it without AWS

The same SQL runs on Aurora and on a local Postgres 16, because the repository code only sees an executor with `execute(sql, params)` and `transaction()`. Locally that's psycopg; in AWS it's the Data API. The PO API handler test creates PO-1042 on a real Postgres and reads it back through the same handler code.

74 tests: the eleven Incoterms with who pays freight, insurance and duty, money and rounding (with Hypothesis), PO validation, the migration splitter, the Data API requests through botocore's Stubber, the database refusing POs that don't add up, the API round trip, and the CloudFormation template (no NAT, min capacity 0, IAM auth on every route).

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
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

[Image: po-1042-created.png - the 201 response with instalments and on_books_at]

[Image: aurora-paused.png - the cluster at 0 ACU in CloudWatch ServerlessDatabaseCapacity]

Idle cost: about $3 a month for the KMS key, the secret, storage and logs. No NAT gateway.

## Close

The three letters on a PO decide who pays the freight, who loses if the ship sinks, and, through the contract, the day the goods appear on your books. Tomorrow the factory's commercial invoice arrives, and Bedrock Data Automation reads it.

Which Incoterm do your suppliers quote, and did anyone ever tell you it should probably be FCA?
