# Know Your Agent, Then Prove It - a Month-End Close, a Hash-Chain Check and an Evidence Pack on S3 Object Lock

Dec 17, 2026 · @Kamran Moazim

[Before posting: nothing here has run on AWS. The chain check ran on real Postgres; the pack, the Lambda and the stack ran against fixtures, fakes and the synthesized template. Deploy `TrueMarginEvidence` once with `-c evidence_retention_days=1` (COMPLIANCE cannot be shortened), invoke the Lambda for 2026-12, walk the "What you should see" table and take the screenshots marked Image. Check the [confirm] items in ADR 0030 first, especially the retention period with the accountant.]

It is January 1st, 07:00 UTC. The importer's December is over. In that month the triage agent proposed a debit note for 5 short lamps, a controller changed how it would be settled, another proposal was rejected, the decision rights settled a 0.85% price variance alone, a freight bill came in $285 over the accrual, and two supplier payments left the bank.

Two people now want answers. The controller asks: can I close December? The auditor, months from now, asks: show me what decided each of those, under which rules and which model, and prove nobody has changed it since.

This is day 30 of TrueMargin, the last day of a 30-day build of an importer's back office on AWS. Days 1 to 29 built the documents, the containers, the landed cost, the books, four agents and the switch that stops them. Today: the month-end close as code, a check of the decision log's hash chain, and a monthly evidence pack written once to a bucket nobody can delete from.

## Closing the month is a checklist with evidence

A small importer's month end is the same eight questions every month. Each one has a number in the books and a fact outside them that the number must agree with.

| # | Check | The books say | Something outside them says | What goes wrong |
| --- | --- | --- | --- | --- |
| 1 | Goods in transit | 1300 holds the shipment | The Incoterm and the on-board date say whose it is | Goods booked before title passed, or left in transit after receipt |
| 2 | Accruals | 2100 freight, 2110 duty | The terminal's dates, bills that arrived after month end | A cost that happened in the month and nobody billed |
| 3 | FX revaluation | 2010 carries CNY at old rates | The ECB rate on the last day | Yuan owed at last month's rate |
| 4 | Inventory | 1310 at weighted average cost | The warehouse count, damaged units apart | A count that does not tie, or a book that does not tie to 1310 |
| 5 | True-ups and margin | 5010 and the margin report | The freight bill against its accrual | A margin called final while costs are still coming |
| 6 | Debit notes | 1320 receivable | Notes a person approved | A receivable nobody approved, or one nobody booked |
| 7 | Payments | Cash and AP | What the bank released | Money that left the bank and not the ledger |
| 8 | Decision log | The hash chain | Last month's head, stored apart | A record changed, removed or moved |

### The cut-off, item by item

**Goods in transit.** PO-1042 shipped FOB Shenzhen, so the goods became the importer's when they were loaded on board on Oct 28 (day 1). On Nov 30 they are on the water: $29,958.45 in 1300 and nothing in the warehouse. That is correct, and the check says so. SHP-1044 has not shipped: 1300 must hold nothing for it. On Dec 31 SHP-1042 has been received, so 1300 must be empty for it.

**Accruals, freight and duty.** On Nov 30, 2100 holds the $4,200 freight quote and 2110 holds nothing, because the 7501 entry summary (day 8) cleared the duty accrual on Nov 27. The freight bill arrived on Dec 28 for $4,485. December has a quieter problem. The terminal recorded 2 days of demurrage ($300) and 2 of detention ($250) on container ONEU7039187, box back on Dec 16 (day 9). The forwarder's bill for it is dated Jan 8. The cost happened in December, so December must carry it.

**FX revaluation.** Dongguan Brightway is owed CNY 31,010 from Oct 28 to Dec 8. Day 18 revalues that payable at each month end: a $23.10 loss at 7.1220 on Oct 31, a $16.44 gain at 7.149 on Nov 30. The check recomputes the entry with `fx.revaluation` and compares it with what was posted. On Dec 31 nothing is owed in yuan, so there is nothing to revalue.

**Inventory.** The warehouse count (day 15) must equal the stock book, and the stock book must equal 1310. Damaged units sit in their own bins and are counted apart, not added to sellable stock.

**True-ups and the margin report.** The $285 over the freight accrual is split by day 19: $4.02 belongs to units already sold and goes to 5010, $280.98 stays in inventory. Day 19 then marks the five December orders' margins final. That is only true if no cost is still coming.

**Debit notes.** The 5 short lamps became a $110 debit note to FSLY (day 13). Approved and not yet applied, it is a receivable in 1320. A note still waiting for a person is not.

**Payments.** Day 26 releases payments in the bank. A released payment must have its ledger entry. A payment approved but not released by month end is still owed and stays in accounts payable.

### What the auditor asks for, and where it is

| The auditor asks | The file in the pack | The test that proves it |
| --- | --- | --- |
| What was in transit at month end, and whose it was | `close/01-goods-in-transit.json` | `test_goods_on_the_water_at_month_end_are_ours_and_in_1300` |
| Costs incurred and not yet billed | `close/02-accruals.json` | `test_free_time_the_terminal_recorded_but_nobody_billed_is_accrued` |
| The rate and the entry for foreign payables | `close/03-fx-revaluation.json` | `test_the_open_yuan_payable_is_revalued_at_the_november_rate` |
| Count against books | `close/04-inventory.json` | `test_the_stock_book_ties_to_1310_and_the_count_matches` |
| Cost variances after receipt, and margins | `close/05-true-ups-and-margin.json` | `test_no_order_is_final_while_its_shipment_still_has_costs_to_come` |
| Supplier claims receivable | `close/06-debit-notes.json` | `test_approved_debit_notes_are_the_1320_receivable` |
| Payments released and their entries | `close/07-payments.json`, `payments/payment-runs.json` | `test_a_released_payment_with_no_ledger_entry_stops_the_close` |
| Who decided what, and proof it is unchanged | `chain/chain-check.json`, `decisions/*` | `test_the_chain_check_finds_a_changed_a_deleted_and_a_reordered_record` |
| Under which rules | `policies/versions.json` (Cedar files by SHA-256, the stop switch's history) | `test_policy_versions_are_the_cedar_files_by_hash_with_the_stop_switch_history` |
| With which model, and did it pass its tests | `models/models.json`, `models/eval-gate.json` | `test_model_versions_and_the_eval_gate_are_in_the_pack` |
| What the agents cost | `costs/shipment-costs.json` | `test_costs_and_payments_come_from_days_28_and_26` |

A test checks that every test named in the checklist exists, so this table cannot drift from the code.

## What I built

![TrueMargin day 30](../diagrams/day30-know-your-agent-then-prove-it.png)

- **`truemargin/evidence/close.py`**: the eight checks, each through the module that owns the rule (`incoterms`, `fx`, `inventory.reconcile`, `margin`, day 9's `FreeTimeRecord`, day 26's `runs`).
- **`truemargin/evidence/chain.py`**: the decision log check, with its own copy of module 5's hash.
- **`truemargin/evidence/pack.py`**: builds the pack and its manifest from inputs, byte for byte the same each time; `verify` is what an auditor runs.
- **`db/evidence_repo.py`**: read-only queries for the log, the ledger, the payments, the debit notes, the stock and the costs.
- **`lambdas/evidence_pack/`** and **`truemargin_stack/evidence.py`**: the monthly Lambda and its own stack, `TrueMarginEvidence`: a KMS key, an Object Lock bucket, the Lambda, the schedule.
- **`truemargin/evidence/release.py`**, **`scripts/public_release.py`** and **`docs/public-release.md`**: what must be removed or scrubbed before the public copy.

The flow: on the 1st, a rule starts the Lambda for last month. It reads the log, the books and the stop switch's history, checks the chain against last month's head, runs the close, and writes the pack once, the manifest last. The auditor downloads it and checks every file against the manifest.

## How it works (follow the numbers)

1. **EventBridge** runs `truemargin-evidence-pack` at 07:00 UTC on the 1st, with two retries.
2. **Aurora, read only.** Every decision record with its exception's type, the journal entries to month end, the stock snapshot and the stock book, debit notes as they stood at month end, payment requests and runs, day 28's latest costs.
3. **AppConfig.** Every deployment of day 29's `agent-switch` profile, and what each version said: drain on or off, and why.
4. **Write the pack.** 20 objects under `packs/2026-12/`, each with a SHA-256 checksum. `manifest.json` goes last; if it is already there, the run stops.
5. **The auditor** downloads the prefix and runs `pack.verify`: every file matches its hash, nothing extra, nothing missing, and the manifest matches its own hash.
6. **Next month** reads this month's `chain/anchor.json` (the last record's id and hash, and the count) and checks the chain against it.
7. **The controller** reads the checklist, posts the fixes, and runs the Lambda with `"final": true`. The final pack goes beside the first under `packs/2026-12/final/`. The first is never replaced.

## The key code

### The same hash as module 5, written again

The check must not trust the code it checks, so it has its own copy of the hash:

```python
def canonical(body: dict) -> bytes:
    def default(o):
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        raise TypeError(f"{type(o).__name__} cannot be in a decision record")
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=default).encode("utf-8")


def record_hash(prev_hash: str, body: dict) -> str:
    return hashlib.sha256(prev_hash.encode("ascii") + b"\n" + canonical(body)).hexdigest()
```

A Hypothesis test feeds both copies arbitrary bodies and asserts they agree.

### Three ways a record goes wrong

```python
for r in records:
    if r["prev_hash"] != prev:
        if r["prev_hash"] in by_hash:
            rep.findings.append(Finding(r["id"], "out_of_order",
                                        f"links to record {by_hash[r['prev_hash']]}, not to the record before it"))
        else:
            rep.findings.append(Finding(r["id"], "record_missing",
                                        "links to a hash no record has: a record before it was removed or rewritten"))
    if record_hash(r["prev_hash"], r["body"]) != r["hash"]:
        rep.findings.append(Finding(r["id"], "content_changed",
                                    "its content no longer gives its stored hash: it was edited after it was written"))
```

A changed record fails its own hash. A removed one leaves the next record pointing at a hash nobody has. A moved one points at a record that exists, but not the one before it.

### The cost that happened in December and was billed in January

```python
for ft in (f for f in c.free_time if f.shipment_ref == ref):
    r = ft.record
    stopped = [d for d in (r.stopped("demurrage"), r.stopped("detention")) if d]
    if not stopped or max(stopped) > c.month_end:
        continue                                   # still running: accrue it next month
    if ft.billed_on is None or ft.billed_on > c.month_end:
        owed += r.demurrage.minor + r.detention.minor
```

The clocks come from the terminal's dates, not from the bill. If they stopped inside the month and the bill did not arrive inside it, the cost is owed and must be in 2100.

### A bucket nobody can empty

```python
self.bucket = s3.Bucket(
    self, "EvidenceBucket", object_lock_enabled=True,
    object_lock_default_retention=s3.ObjectLockRetention.compliance(Duration.days(days)),
    versioned=True, encryption=s3.BucketEncryption.KMS, encryption_key=self.key, bucket_key_enabled=True,
    block_public_access=s3.BlockPublicAccess.BLOCK_ALL, enforce_ssl=True, minimum_tls_version=1.2,
    object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED, removal_policy=RemovalPolicy.RETAIN)
```

COMPLIANCE, not GOVERNANCE. In GOVERNANCE mode anyone with `s3:BypassGovernanceRetention` can delete a locked object, and that includes the account's own admins, the people the auditor needs us not to rely on. In COMPLIANCE mode nobody can shorten or remove the retention, root included. Seven years (2,557 days) covers CBP's five years for entry records (19 CFR 163.4) and the usual three to seven for tax records [confirm]. On top of the lock, a bucket policy denies every principal the seven actions that delete, shorten or bypass it.

### Every upload carries its own checksum

```python
def put(bucket: str, key: str, body: bytes) -> None:
    ctype = "text/markdown" if key.endswith(".md") else "text/csv" if key.endswith(".csv") else "application/json"
    s3().put_object(Bucket=bucket, Key=key, Body=body, ContentType=ctype, ChecksumAlgorithm="SHA256",
                    ChecksumSHA256=base64.b64encode(bytes.fromhex(pack.sha256(body))).decode("ascii"))
```

S3 refuses an upload to an Object Lock bucket without a Content-MD5 or checksum header. The SHA-256 S3 checks is the same one the manifest lists.

## The gotcha: the switch history said the agents were always stopped

The first pack built from day 29's switch history (a fixture in AppConfig's documented response shape) said drain was on for every deployment, with the reason "the agent switch could not be read". Day 29's game day turned it on once and off again.

The reason: `GetHostedConfigurationVersion` returns the document as stored, a feature flags document with `version`, `flags` and `values`. The agents never see that. AppConfig serves them only `values`, and day 29's `switch.drained` reads that shape. Given the stored shape, it found no `drain_agents` at the top, counted it as unreadable, and an unreadable switch counts as drained, on purpose. The rule that makes the switch safe made the history wrong.

The fix is one function that unwraps `values` before asking `switch.drained`, and a test that feeds it the stored shape:

```python
def served(content: bytes | str | dict | None):
    if content is None:
        return None
    try:
        doc = content if isinstance(content, dict) else json.loads(content)
    except (ValueError, TypeError):
        return content
    return doc["values"] if isinstance(doc, dict) and isinstance(doc.get("values"), dict) else doc
```

Read history with the same code that reads the present, and check it against a day you know.

## What the hash does not cover

The chain check found a gap in module 5, and the pack reports it every month under `notCoveredByHash` instead of hiding it.

| Column | In the hashed body? |
| --- | --- |
| `actor_kind` (person, agent, system) | Never |
| `evidence` | Proposals only |
| `actor` | Repeated as `actor` or `decidedBy`, except on auto-resolutions |
| `kind`, `exception_id`, `created_at` | Repeated, except `kind` on auto-resolutions |

Module 5 hashes the body, not the row. Where the body repeats a column, the check compares them, so an approval re-assigned to another person is caught on real Postgres. But a proposal re-labelled from `agent` to `person` passes, and so does module 5's own `verify_chain`. Two other changes pass any chain on its own: deleting the newest records, and rewriting every record with fresh hashes. Last month's anchor, in a bucket nobody can delete from, catches both, from the second pack on. The fix belongs to module 5: hash the columns with the body, with a version field so old records still verify. I left module 5's code alone and wrote it down in ADR 0030.

## Testing it without AWS

Nothing was deployed:

- **The chain check on real Postgres.** Module 5's own `triage_repo.append` writes the running example's nine records. A superuser turns the append-only triggers off for the session (`session_replication_role = replica`, the access the check exists to catch), then changes the $110 credit to $11, deletes the rejection, and swaps an approval with the proposal after it. The check names each: `content_changed` at record 4, `record_missing` at 7, `out_of_order` at 4, 5 and 6. The untouched chain passes, and module 5's `verify_chain` agrees.
- **The close** replays the running example through the real posting rules, from the Sep 5 deposit to the Dec 28 freight bill, and runs at Nov 30 and Dec 31.
- **The pack** is built from fixtures and verified against its manifest; a changed, added or removed file is caught, and so is a manifest edited to match a changed file.
- **The Lambda** runs against a fake S3 that refuses overwrites, a fake AppConfig and the fixture example.
- **The public release scan** runs on a throwaway tree with one of each thing planted, and the tree is compared byte for byte after the dry run.

Day 30 adds 85 tests. The whole suite has 2,460. They cover:

- module 5's hash and day 30's copy on arbitrary bodies
- a changed, deleted, reordered and re-labelled record, a cut tail and a rewritten chain
- each close item ok, and each one failing the way it fails in real books
- every file of the pack, its manifest, and the same bytes from the same inputs
- write once, a checksum on every object, the manifest last, last month's anchor
- the stack: COMPLIANCE for 2,557 days, the bucket policy, the writer's least privilege, the app stack untouched

What the close says for the running example:

| Month end | Ready | What it found |
| --- | --- | --- |
| Nov 30 | Yes | $29,958.45 in transit for SHP-1042; $4,200 freight accrued; CNY 31,010 revalued at 7.149, posted |
| Dec 31 | No | Accrue $550 free time on ONEU7039187; five "final" margins with $550 still to come; a $5,722.18 Keystone payment released on Dec 9 and not in the books; Bluewater's $4,485 approved and not released (a note, not a fix) |

The Keystone one is not planted. Day 26 releases a supplier bill payment and announces it as `Supplier Bill Paid`, and no posting rule books it. The cash leaves the bank and not the ledger. The close will report it every month until a rule exists.

## Deploy and see it working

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

[Image: pack-objects.png - the 20 objects under packs/2026-12/ in the S3 console]

[Image: object-lock-retention.png - one object's Object Lock retention: Compliance]

[Image: delete-denied.png - the delete-object call refused]

Cost: one Lambda run a month, a few hundred KB stored per pack, one KMS key at $1 a month. Check current prices before you deploy [confirm].

## Thirty days, from a factory invoice to a final margin

The running example followed one order for 30 days. Here is the path it took, and what proved each step.

| Days | Step | What proves it |
| --- | --- | --- |
| 1-5 | The PO, the 30% deposit ($4,152 on Sep 5), the invoice and packing list read by Bedrock Data Automation, supplier codes matched to SKUs, a changed bank account held | Blueprint outputs checked against the printed documents; flags raised as exceptions with owners |
| 6-10 | The container tracked to the terminal, the late ship's customers found, duty per line on the 7501 ($5,722.18), the freight bill against the quote, landed cost allocated | A state machine per container; duty by HTS line and rate date |
| 11-15 | Received with 5 lamps short and 3 tables damaged, a three-way match, a $110 debit note, a stock count reconciled | Counts as facts, invoices as claims |
| 16-20 | Double-entry books: goods in transit at $29,958.45 on Nov 30, yuan revalued, a true-up of $4.02 to COGS and $280.98 to stock, QuickBooks sync | Every number from pure Python, every entry keyed |
| 21-25 | Exceptions in one inbox, a triage agent that proposes, Cedar decision rights, approvals by people, letters drafted for a person to send | Decision records, hash chained |
| 26-30 | Payments released by two people in the bank, release gates from evals, cost per shipment, a switch that stops every agent, and today's close and pack | A game day, a close checklist, a pack an auditor can check |

What is still [confirm]: five ADRs and four articles carry [confirm] items, today's included. The ones that matter most: AgentCore Policy accepting the IamEntity permit and the bare forbid (day 29), the retention period for these records (today), the AgentCore Evaluations shapes (day 27), and the AWS prices quoted in the articles.

What never ran live:

- **Nothing was deployed.** Every day ended with `cdk synth` and the tests passing. The first deploy is still ahead.
- **No external system was called.** Shopify, QuickBooks Online, Cin7 Core, Terminal49, Mercury, the USITC tariff schedule and the ECB rates run against fixtures written by hand from their documented shapes, not captured responses.
- **No model was called.** The agents' answers that day 27's gate scores are synthetic recordings, written to stand in for the pinned model.
- **Bedrock Data Automation never read a PDF.** Its outputs were written to match the generated documents.
- **Some numbers disagree between modules.** Day 8's entry summary dates the entry Dec 2 with $4,474.90 duty; the ledger fixture files it Nov 27 at $5,627.73 plus fees. The warehouse received on Dec 2; the terminal released the box on Dec 10. Each module is consistent with itself, and the first live run will pick one.

The repo goes public next, from a scrubbed copy with a fresh history. `scripts/public_release.py --dry-run` lists what must change first, and `docs/public-release.md` is the plan.

## Close

An agent you cannot audit is one you have to trust. Thirty days in, TrueMargin's agents propose, people decide, code does every number, and once a month a pack says what happened, under which rules and models, and proves it has not changed since. The one thing it cannot prove is a column module 5 never hashed, and it says so.

If your agents were audited tomorrow, which of their decisions could you prove?
