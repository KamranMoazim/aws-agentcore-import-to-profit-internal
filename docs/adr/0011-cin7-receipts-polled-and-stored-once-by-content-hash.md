# 0011: Cin7 Core receipts, polled on a schedule, stored once by content hash, checked against the packing lists

Status: accepted, day 11

## Context

The containers have landed. From here the warehouse knows things accounting does not: how many cartons came off the truck, how many units were in them, and which ones were crushed. Oakline Home's goods go to a 3PL, Harborview 3PL in Newark, which runs Cin7 Core. Its receiving team counts each delivery into stock against our purchase orders and books every count into a bin. A damaged carton is still received (it arrived, and under FOB it is ours), but it goes into a damage bin, `QUARANTINE`, not onto a pick face.

In the running example, SHP-1042 (one 40HC, two POs) is received in two passes:

- Pass 1, 2026-11-24: PO-1042 (Foshan). 240 OAK-SIDE-NAT, 3 of them into QUARANTINE. 95 LAMP-CER-SAGE against 100 on the PO and invoice. The packing list showed 19 cartons of 5, so the factory shipped short (day 3).
- Pass 2, 2026-11-25: PO-1043 (Dongguan). 400 THROW-LIN-130, clean. 203 THROW-LIN-150 against 200: 3 over, 1.5%, 256.50 CNY at the PO price.
- On 2026-11-25 Cin7 returns pass 1 again. Its `LastUpdatedDate` moved (put-away touched it) and the lines come back in another order. Nothing that was counted changed.

The packing lists are our ASN, the advance notice of what is coming. Nobody sends a separate ASN document in this flow.

Questions: how to get receipts out of Cin7, how to keep the credentials, how to make sure a receipt seen twice is stored once while a real correction is not lost, and which differences go where.

## Options

**Getting the data**

1. **Webhooks.** Cin7 Core can call a URL on some events. We would need a public endpoint, signature checks, and a way to catch up after missed calls anyway. The 3PL owns the Cin7 account, so subscribing is their configuration, not ours.
2. **Poll the API on a schedule.** `GET purchaseList?UpdatedSince=` finds purchases changed since the last run; `GET advanced-purchase?ID=` returns the stock received tasks with their lines and bins. One read-only key, no inbound endpoint, and a missed run is caught up by the next.

**Storing what comes back**

3. **Insert every response.** Simple, and every overlap or repost becomes a second receipt. Stock is counted twice.
4. **Upsert in place by Cin7's TaskID.** One row per receipt, but a corrected count (the warehouse finds two more lamps) overwrites the first one, and the exception raised from it points at numbers that no longer exist.
5. **Version by content hash.** Key by TaskID, fingerprint the content. Same fingerprint: a sighting. Different fingerprint: a new version, the old one kept and marked superseded.

## Decision

- **Option 2, every 30 minutes.** EventBridge Scheduler (`truemargin-cin7-poll`, `rate(30 minutes)`) invokes the `cin7_poll` Lambda (timeout 300 s, outside the VPC, Data API only). The target has 2 retries and a maximum event age of 20 minutes, so a late retry never overlaps the next run. The schedule gets its own IAM role, allowed to invoke this one function, with `aws:SourceAccount` and `aws:SourceArn` conditions naming this schedule. CDK's default for a `LambdaInvoke` target without a role is a role shared by every schedule in the stack; day 6's Terminal49 poll should not inherit this one's rights.
- **The cursor.** `inventory.sync_cursor` keeps where the last successful poll ended. The next asks for `UpdatedSince` = cursor minus 15 minutes (Cin7 stamps changes in its own time; the overlap catches a slow commit). The first run looks back 7 days. The cursor moves only after the whole poll succeeds, so a failure halfway means the next run asks again, and the hash makes that harmless.
- **Calls kept small.** Purchases whose `StockReceivedStatus` is `NOT AVAILABLE` or `VOIDED` are skipped without the second call. Purchases whose order number is not one of ours (`PO-` and a number we issued) are listed as ignored, not stored.
- **Header auth from one secret.** `truemargin/cin7-core` holds `{"account_id": ..., "application_key": ...}`, encrypted with the account's default Secrets Manager key. The Lambda reads it on every run (a rotated key works on the next run, no redeploy), sends it as `api-auth-accountid` and `api-auth-applicationkey`, and logs only the account id. `Credentials.__repr__` hides the key, and a malformed secret raises an error that does not echo its value. CDK creates the secret with `account_id` = `REPLACE_ME`; until a person fills it in, the poll returns `not_configured` and calls nothing.
- **Rate limits.** Cin7 Core allows 60 calls per 60 seconds per account. The client keeps a sliding window and waits before the 61st call. On a 429 (the 3PL's own staff and apps share the same limit) it waits for `Retry-After`, or 60 seconds if there is none, and tries again, up to 4 retries. 5xx gets an exponential backoff capped at 30 seconds. 401 and 403 fail at once with a message to check the credentials.
- **Option 5 for storage.** `inventory.receipt` is keyed by (`source`, `external_task_id`, `version`), with a partial unique index allowing one `is_current` row per task. The content hash is SHA-256 over the purchase, PO, warehouse, date and each count as (SKU, bin, batch, quantity), sorted. It leaves out `LastUpdatedDate`, product names and line order: Cin7 changes those without anyone recounting. `LastUpdatedDate` is still kept in `external_updated_at` for audit. A changed repost becomes version 2; version 1 gets `is_current = false` and `superseded_by`. `save_receipt` locks the current row (`FOR UPDATE`) and retries on a unique violation, so two polls racing store one version.
- **Damaged is a bin, not a flag.** Cin7 has no "damaged" field on a received line. Units booked into `QUARANTINE`, `DAMAGED` or `DMG` (`DAMAGE_BINS`, agreed with the 3PL) count as damaged. `inventory.receipt_line` stores received and damaged; `accepted_quantity` is a generated column. The view `inventory.received_by_sku` adds up current versions per PO and SKU.
- **Quantities are whole units read as Decimal.** JSON numbers are parsed with `parse_float=Decimal`. `parse_quantity` refuses floats, fractions, negatives and booleans; a bad line is reported as a problem for that task and the rest of the poll goes on.
- **A PO is closed when Cin7 says so.** Purchase status `RECEIVED`, `INVOICED`, `CREDITED` or `COMPLETED` moves our `purchasing.purchase_order.status` to `received` (only forward, from `issued`, `confirmed` or `shipped`). Only `AUTHORISED` stock received tasks are stored; a `DRAFT` task is a count in progress.
- **The ASN check** (`truemargin/receiving/asn.py`, pure Python) holds the current receipts of a shipment against the latest packing list of each PO (`stated` = what the list and invoice say, `packed` = cartons x units per carton), or against the PO lines if no packing list arrived. It runs after every poll for each shipment touched, from the database, so the order receipts arrive in does not matter. Findings replace that shipment's rows in `inventory.receiving_finding`:

  | Code | When | Owner | Exception now |
  | --- | --- | --- | --- |
  | `damaged` | any units in a damage bin | ops | yes: FOB means the risk is ours, a claim on our insurer or the carrier, notice within 3 days |
  | `short_in_transit` | PO closed, received below packed | ops | yes: lost between factory and dock |
  | `short_packed` | PO closed, received and packed both below stated | ap_clerk | no: a matching question for day 12 |
  | `over` | PO closed, received above stated | ap_clerk | no: a tolerance call for day 12 |
  | `not_on_asn` | counted against a PO whose packing list does not announce it | ops | yes |

  Nothing about quantity is said until the PO is closed: a short after pass 1 of 2 is not a short. Damage is raised at once, because the notice clock starts at delivery.
- **Exceptions.** `ops.exception` uses the columns agreed across the build (`exception_key` unique, `type`, `stage`, `status`, `owner_role`, `title`, `supplier_code`, `po_number`, `shipment_ref`, `document_id`, `amount_minor`, `currency`, `evidence`, `raised_by`, `raised_at`) and is created with `IF NOT EXISTS`, since day 5 may create it first. The key is `receiving:{shipment}:{po}:{sku}:{code}`. A repeat poll updates an open exception in place and never reopens or rewrites one a person has closed.
- **A read-only route.** `GET /receiving/{shipmentRef}` (IAM auth) returns stated, packed, received, damaged and accepted per SKU, the findings, and every receipt version with its sighting count.
- **Stock on hand** is parsed (`ref/productavailability`, `truemargin/inventory/stock.py`) but not polled or stored today. Day 15 compares it with what we think we hold.

## Consequences

- Corrections are visible: the API lists version 1 and version 2 of a receipt, and the exception follows the current one.
- Day 12 owns the 2% tolerance and the three-way match. Today the lamp short (5 units, 110.00 USD, 5%) and the throw over (3 units, 256.50 CNY, 1.5%) are findings for the AP clerk, not exceptions. Day 12 decides that the lamps break the rule and the throws do not.
- Cin7 product SKUs are ours. The 3PL's Cin7 uses our SKU codes, and `truemargin/receiving/sku_map.py` maps the factories' item codes to them for the four running-example items. It is a stub: day 4's SKU master replaces it. An unmapped item shows as `UNMAPPED:<code>` and produces `not_on_asn`.
- A receipt links to a shipment only when its PO is in exactly one shipment (`logistics.shipment_po`). A PO split over two containers needs the container on the receipt; that waits for day 6.
- If the 3PL uses other damage bin names, `DAMAGE_BINS` must change, or damaged stock is counted as sellable. It is written down here and in the module README because it is an agreement, not a fact in the data.
- The 15-minute overlap means most purchases come back on the next poll. Each costs one `advanced-purchase` call. At 30-minute intervals and a few dozen open POs, that is well under the 60 calls a minute.
- `integrations/` is added to the Lambda bundle's shared packages.
- **Not run live.** The fixtures in `tests/fixtures/cin7/` were written by hand to the field names in Cin7 Core's v2 API reference (`PurchaseList` fields such as `ID`, `OrderNumber`, `Status`, `StockReceivedStatus`, `LastUpdatedDate`; stock received tasks with `TaskID`, `Status` and `Lines` carrying `ProductID`, `SKU`, `Quantity`, `Location`, `BatchSN`, `Received`). The advanced purchase lines were not checked against a live response; the parser also accepts the spellings `DateReceived`, `IsReceived` and `Batch`. No Cin7 account was created.
- **To run against the 14-day trial:** sign up for a Cin7 Core trial, create an API application under Integrations > API, and enter a purchase order with a stock received task. Then, without deploying anything, run `CIN7_ACCOUNT_ID=... CIN7_APPLICATION_KEY=... python3 scripts/live_cin7.py --days 7 --record /tmp/cin7` (or `make live-cin7`). It makes only GET calls and writes recordings in the fixture format without the auth headers; compare them with the fixtures and fix the parser where they differ. After a deploy, put the same values into the secret: `aws secretsmanager put-secret-value --secret-id truemargin/cin7-core --secret-string file://cin7.json`, then invoke the poll Lambda once.
- Nothing was deployed. `cdk synth` and the test suite (353 tests) pass.
