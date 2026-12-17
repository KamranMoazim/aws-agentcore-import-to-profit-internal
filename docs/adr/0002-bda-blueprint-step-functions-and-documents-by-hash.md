# 0002: Bedrock Data Automation with a custom blueprint, a polling Step Functions workflow, and documents identified by hash

Status: accepted, day 2

## Context

Suppliers email commercial invoices as PDFs. Two factories in the running example lay them out differently: Foshan Lianyi writes `Oct. 18, 2026`, `USD` and `FOB Yantian, Shenzhen`; Dongguan Brightway writes `2026/10/24`, `RMB` and `FOB SHENZHEN`. The same invoice is often forwarded twice (the factory sends it, the forwarder copies it), and sometimes re-exported with a new file but the same number.

What the system reads from an invoice decides what gets paid and, later, what customs values the goods at. So every value needs a source a person can check, and anything that disagrees with the PO has to reach a person before money moves.

Options for reading the PDF:

1. **Textract AnalyzeExpense.** Good at receipts and invoices, fixed field set. No Incoterm, no named place, no HS code per line, no bank block.
2. **A foundation model with a prompt.** Flexible, but the output shape, confidence and page geometry are ours to build and keep honest.
3. **Bedrock Data Automation (BDA) with a custom blueprint.** We declare the fields in a JSON Schema with an instruction for each; BDA returns values plus confidence and bounding boxes per field (explainability), and can classify and split multi-document PDFs on later days.

How to drive it: BDA's runtime API is asynchronous (`InvokeDataAutomationAsync`, then `GetDataAutomationStatus`).

## Decision

- **BDA, one custom blueprint per document type**, stored in the repo (`truemargin/blueprints/commercial_invoice.json`) and deployed by CDK (`AWS::Bedrock::Blueprint`, `AWS::Bedrock::DataAutomationProject`). The CloudFormation template carries the same file, and a test checks that.
- **Money and quantities come back as strings.** The blueprint types `unit_price`, `amount`, `total_amount` and `quantity` as `string` with "exactly as printed". Parsing to integer minor units happens in our code, which refuses formats it would have to guess at (`1.234,50`, `03/10/2026`).
- **One Step Functions execution per S3 object**, started by EventBridge on `Object Created` under `mail/` or `uploads/`. A Map runs each PDF through: skip if seen, start BDA, wait 15 s, check, loop until `Success`, an error, or 40 checks. Every Lambda task has the default Lambda retries and a catch that marks the document failed, so one bad PDF never fails the others.
- **Documents are identified by SHA-256.** The intake Lambda writes each PDF to `documents/<sha256>.pdf` with `If-None-Match: *` and registers it with `ON CONFLICT (sha256) DO NOTHING`. A repeat is a second row in `docs.document_sighting`, and the workflow skips BDA for it. A different file with the same supplier and invoice number is caught by `UNIQUE (supplier_id, invoice_number)` and goes to review.
- **Fields are stored flat with their source**: `docs.extracted_field(path, value, confidence, page, bbox)`. Fields that move money (`invoice_number`, `po_number`, `currency`, `incoterm`, quantities, prices, amounts, bank) need confidence 0.80; others 0.60.
- **The bank account number is cut to its last four characters** before it is stored. The supplier file keeps SWIFT and last four; any difference is an error that holds the invoice.
- **SES inbound is optional** (`-c inbox_domain=...`): a receipt rule with spam/virus scanning and TLS required writes raw MIME to `mail/`. Without a domain, PDFs go to `uploads/`.

## Consequences

- Each new document type (packing list on day 3, bill of lading on day 6) is one more blueprint file and one more parser; the workflow does not change.
- Polling costs a Lambda call every 15 s per document in flight. At two containers a month this is a few hundred invocations; a callback (BDA's EventBridge notification with a task token) is worth it only at much higher volume.
- The `CheckExtraction` task originally passed its input with `payload=TaskInput.from_json_path_at("$.job")`, which with `payload_response_only=True` renders `"Parameters": "$.job"`, a string where ASL requires an object. CDK synthesized it without complaint. The fix is `input_path="$.job"`, and `tests/support/asl.py` now validates every definition and walks it with stubbed tasks, so this class of mistake fails a unit test instead of a deployment.
- The receipt rule set has to be made active once by hand (`aws ses set-active-receipt-rule-set --rule-set-name truemargin-inbound`), and the domain's MX record must point at `inbound-smtp.us-east-1.amazonaws.com`. CloudFormation cannot activate a rule set.
- The recorded BDA outputs in `tests/fixtures/bda/` follow BDA's documented custom output shape and match the text printed on the generated invoices (a test checks that), but they were not captured from a live call. Day 2's "deploy and see" step replaces them with real output.
- BDA reads the input and writes the output with the caller's permissions, so the start Lambda holds `s3:GetObject` on `documents/*` and `s3:PutObject` on `bda-output/*`, and nothing else in S3.
