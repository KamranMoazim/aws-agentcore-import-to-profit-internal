# A Factory Invoice Is a Contract. Read It Like One - Bedrock Data Automation, Step Functions and a Hash

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 2, email or upload the two sample invoices, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Two invoices arrive for the same container. One says `USD 13,840.00`, `Oct. 18, 2026`, `FOB Yantian, Shenzhen`. The other says `RMB 44,300.00`, `2026/10/24`, `FOB SHENZHEN`.

Both are correct. Both are also slightly different from the purchase orders they answer, and one of those differences matters.

This is day 2 of TrueMargin, a 30-day build of an importer's back office on AWS. Yesterday Oakline Home Co. sent two purchase orders to two Chinese factories. Today the factories bill us, and Bedrock Data Automation reads the bills.

## What a commercial invoice is

The commercial invoice is the seller's bill, and much more than a bill:

- **For the buyer**, it's what the factory says it shipped and what it wants paid.
- **For customs**, it's the starting point for the value of the goods, their description, and their country of origin. US customs works from the price actually paid, so a wrong invoice becomes a wrong duty bill.
- **For the bank**, it says where the money should go. That makes it the favourite document of fraudsters.

A factory invoice for a sea shipment usually carries:

| Block | What it says | Why we care |
| --- | --- | --- |
| Seller, buyer, consignee | Who sells, who pays, who receives | The seller must be the supplier on our PO |
| Invoice number and date, our PO number | Identity of the bill | Matching, and catching the same bill twice |
| Trade terms | `FOB Yantian, Shenzhen` | Who paid for what, and when the goods became ours (day 1) |
| Currency | `USD`, `RMB` | RMB is the currency's name, CNY its ISO code. Both appear |
| Lines | Item code, description, HS code, origin, quantity, unit price, amount | Held line by line against the PO |
| Totals and payment | Total, deposit received, balance due | 30% + 70% must equal the total |
| Bank block | Beneficiary, bank, SWIFT, account | Never trusted. Payment details come from the supplier file |
| Shipping marks | `OAKLINE / PO-1042 / NEWARK` | Ties cartons to the order (day 3) |

The HS code on a Chinese invoice is the *export* code, usually six digits (`9403.60`). The US import code has ten and may not agree. That's day 8.

## Reading it against the PO

The PO is what we agreed. The invoice is what the factory says happened. Every difference is a mistake, a change nobody wrote down, or fraud, and each needs a different person:

| Difference | Severity | Who looks |
| --- | --- | --- |
| Currency differs from the PO | Error | Buyer. Usually a wrong template, sometimes a quiet price change |
| Incoterm differs (FOB became CIF) | Error | Buyer. It changes who paid freight and when the goods became ours |
| Named place differs (`SHENZHEN` vs `Yantian, Shenzhen`) | Warning | Nobody, today. Shenzhen has several terminals; Yantian is one of them |
| Unit price differs | Error | Buyer |
| More shipped than ordered | Error | Buyer, before paying for goods nobody ordered |
| Less shipped than ordered | Warning | Recorded. The rest may follow in the next container |
| Lines don't add up, or deposit + balance isn't the total | Error | Accounts payable |
| Bank details differ from the supplier file | Error, payment held | Someone who phones the factory on a known number |

The last row is the one that matters. "We changed banks, please pay the balance to this new account" is the most common way importers lose money. Our PO already says we never act on bank details sent by email. Now the system checks it too.

In the running example, both invoices pass. The Dongguan one gets a warning for `FOB SHENZHEN`, and one HS code BDA read with low confidence is flagged for a person to look at.

## What I built

![TrueMargin day 2](../diagrams/day02-reading-a-factory-invoice.png)

```
Factory email                      or a PDF dropped in uploads/
  -> SES inbound rule              spam + virus scan, TLS required, raw MIME to S3 mail/
  -> S3 Object Created             EventBridge rule: mail/ and uploads/ only
  -> Step Functions                one execution per object, Map per PDF
       Intake Lambda               SHA-256, stored with If-None-Match, seen before? skip
       Extract Lambdas             InvokeDataAutomationAsync, then poll every 15 s
       Bedrock Data Automation     custom commercial invoice blueprint
       Normalize Lambda            parse, check against the PO, mask the account number
  -> Aurora (docs schema)          fields with page, box and confidence; the invoice; its checks
```

New code:

- `truemargin/blueprints/commercial_invoice.json`: the BDA blueprint, 27 fields, each with an instruction.
- `truemargin/bda.py`: flattens BDA's output into fields with a path, value, confidence, page and bounding box.
- `truemargin/invoices.py`: parses currencies, amounts, quantities and dates, then holds the invoice against the PO and the supplier file.
- `truemargin/mail.py`: reads raw email the way SES stores it.
- `db/migrations/V003__documents.sql`: inbound messages, documents, sightings, extracted fields, invoices, invoice lines, checks.
- Three Lambda packages and `truemargin_stack/documents.py` for the blueprint, project, workflow, rule and SES.

## How it works (follow the numbers)

1. The factory emails the invoice to `invoices@` your domain.
2. SES scans it and writes the raw message to `mail/` in the inbox bucket.
3. S3 sends "Object Created" to EventBridge.
4. The rule starts one Step Functions execution for that object.
5. The intake Lambda records the sender and SES's SPF, DKIM, spam and virus verdicts, drops the mail if the virus verdict is FAIL, and stores each PDF under its own hash. Not a PDF, or not starting with `%PDF-`? Skipped, with a reason.
6. For each new PDF, the start Lambda calls `InvokeDataAutomationAsync` with the TrueMargin project. The workflow waits 15 seconds and checks, until the job succeeds, fails, or 40 checks pass.
7. BDA reads the PDF with the commercial invoice blueprint.
8. The normalize Lambda reads `job_metadata.json`, then the custom output, and parses it.
9. It stores every field with its source, the invoice and its lines, and the checks, in one transaction. Errors put the document in `needs_review`.

## The key code

### The blueprint asks for money as text

```json
"unit_price": {
  "type": "string",
  "inferenceType": "explicit",
  "instruction": "Unit price exactly as printed, with thousands separators and decimals, without the currency."
}
```

A blueprint can type a field as `number`. Then `13,840.00` comes back as a float, and day 1 spent a whole module making sure no float ever touches money. As text, our parser decides, and it refuses what it would have to guess:

```python
def parse_amount(text):
    t = re.sub(r"[^\d.,\-]", "", text)
    if t.count(".") > 1 or ("," in t and "." in t and t.rfind(",") > t.rfind(".")):
        raise ValueError(f"amount {text!r} uses a format we do not guess at")
    if re.search(r",\d{1,2}$", t):
        raise ValueError(f"amount {text!r} may use a decimal comma")
    return Decimal(t.replace(",", ""))
```

Dates work the same way. `2026/10/24` is fine. `03/10/2026` could be March or October, so it's refused and a person decides.

### Every value keeps its source

BDA returns two trees with the same shape: the values, and for each value its confidence and geometry. We walk them together:

```python
def _leaf(path, value, explain):
    text = None if value is None else str(value).strip()
    if path in MASKED and text:
        text = "****" + "".join(ch for ch in text if ch.isalnum())[-4:]
    geometry = (explain.get("geometry") or [{}])[0]
    box = geometry.get("boundingBox")
    return Field(path=path, value=text, confidence=_num(explain.get("confidence")),
                 page=int(geometry["page"]) if geometry.get("page") is not None else None,
                 bbox=BBox(*(float(box[k]) for k in ("left", "top", "width", "height"))) if box else None)
```

`line_items[1].unit_price` is stored with page 1 and a box. On day 21 the agent will quote that, and a person can check what it was looking at.

The account number never reaches the database in full. Payments use the supplier file.

### The same PDF twice is one BDA job

```python
key = f"documents/{sha[:2]}/{sha}.pdf"
s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/pdf", IfNoneMatch="*")
```

```sql
INSERT INTO docs.document (sha256, ...) VALUES (:sha, ...)
ON CONFLICT (sha256) DO NOTHING
RETURNING id, status
```

No row back means we've seen it. The workflow's Map checks `duplicate` and goes straight to `SkipDuplicate`. A re-exported PDF has a new hash but the same invoice number, and `UNIQUE (supplier_id, invoice_number)` catches that.

### Polling, with a limit

```python
done = sfn.Choice(self, "ExtractionDone?")
done.when(sfn.Condition.string_equals("$.job.status", "Success"), normalize)
done.when(sfn.Condition.or_(sfn.Condition.string_equals("$.job.status", "ServiceError"),
                            sfn.Condition.string_equals("$.job.status", "ClientError")), mark_failed)
done.when(sfn.Condition.number_greater_than_equals("$.job.attempts", MAX_POLLS), mark_failed)
done.otherwise(wait)
```

A loop without a limit is a bill without a limit. The check Lambda counts attempts, and after 40 (10 minutes) the document is marked failed with the reason.

## The gotcha: valid CDK, invalid ASL

My first version passed the job to the check step like this:

```python
tasks.LambdaInvoke(self, "CheckExtraction", lambda_function=check_fn,
                   payload=sfn.TaskInput.from_json_path_at("$.job"),
                   payload_response_only=True, result_path="$.job")
```

`cdk synth` was happy. The definition it wrote was not:

```json
"Parameters": "$.job"
```

ASL wants `Parameters` to be an object. Step Functions would have rejected the state machine at deploy time, after Aurora, the BDA project and every Lambda were already up. The fix is one argument, `input_path="$.job"`.

The lesson is the test. `tests/support/asl.py` is a small ASL checker and runner: it validates the definition (every `Next` exists, every Choice has a default, every path is a path, Parameters is an object) and then walks it with stubbed tasks. That's how the test suite knows a duplicate never reaches BDA and a job stuck `InProgress` stops after exactly 40 checks.

## Testing it without AWS

143 tests now, 69 new:

- The blueprint is valid for BDA (every leaf has a type, inference type and instruction; money is a string), and the CloudFormation template carries the same file.
- The recorded BDA output for both invoices matches the text printed on the generated PDFs, word for word.
- Currencies (`RMB` is `CNY`), amounts, quantities (Hypothesis), dates, and the ones we refuse.
- Every PO difference in the table above, and new bank details holding the invoice.
- Mail parsing: SPF and DKIM verdicts, a virus FAIL, a `.jpg`, a fake PDF, and a `../../etc/` file name.
- On a real Postgres: two PDFs from one mail, the same PDF forwarded twice (one document, two sightings), an infected mail, a manual upload, the start, check and failed Lambdas through botocore's Stubber, both invoices normalized, the same invoice number in a new file, no blueprint match, an unknown PO.
- The workflow walked through five paths, and IAM: the check Lambda can read job status and nothing else.

The recorded BDA outputs follow BDA's documented output shape but weren't captured from a live call. The first deploy replaces them with real ones.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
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

[Image: workflow-graph.png - the Step Functions graph with the Map, the poll loop and Normalize]

[Image: extracted-fields.png - a query of docs.extracted_field showing value, confidence, page and box]

Cost: BDA custom output is billed per page, so two one-page invoices a container is cents. Step Functions standard transitions, a few hundred Lambda calls and the S3 objects are cents too.

## Close

An invoice is the factory's claim about what happened. Today the system reads that claim, keeps where each word came from, and holds it against what we agreed.

Tomorrow the packing list arrives: cartons, weights and cubic metres. It's where the container's truth lives, and its carton count doesn't quite agree with the invoice.

Has a supplier ever sent you "new bank details" by email?
