# 0030: A monthly evidence pack on S3 Object Lock, a chain check against module 5's hash, and the close as code

Status: accepted, day 30

## Context

By day 29 TrueMargin decides things in four places: agents propose, people approve or edit, the decision rights settle small variances alone, and the payment path moves money with two people. Module 5 writes every one of those decisions to `ops.decision_record`, a table that refuses UPDATE, DELETE and TRUNCATE, with each record's hash chained on the one before (`truemargin/triage/decision_record.py`).

Month end asks two questions of all of it. The controller asks: are the books ready to close? An auditor asks: show me what decided, under which rules and which models, and prove nobody changed it since. Neither is answered by a dashboard. The first needs a checklist run against the books. The second needs files that can be handed over and checked without trusting us.

The app stack is at 493 of CloudFormation's 500 resources.

## Decision

- **Its own stack, `TrueMarginEvidence`.** A KMS key, the bucket, one Lambda, one schedule, one log group. The app stack gets one wiring line in `app.py` and nothing else (a test checks that `app_stack.py` never names the evidence stack).
- **S3 Object Lock in COMPLIANCE mode, 7 years (2,557 days) by default.** GOVERNANCE lets anyone with `s3:BypassGovernanceRetention` delete a locked object, which includes the account's admins: that is the person an auditor needs us not to be able to rely on. COMPLIANCE lets nobody, root included, shorten or remove the retention. Seven years covers CBP's five-year recordkeeping for entries (19 CFR 163.4) and the usual three to seven for tax records [confirm with the accountant]. Versioning on (Object Lock needs it), KMS with a bucket key, TLS 1.2 or later, public access blocked, ACLs off, and a bucket policy that denies every principal `DeleteObject`, `DeleteObjectVersion`, `BypassGovernanceRetention`, `PutObjectRetention`, `PutBucketObjectLockConfiguration`, `PutLifecycleConfiguration` and `DeleteBucket`. The key and bucket are RETAIN.
- **One pack per month, written once.** On the 1st at 07:00 UTC, EventBridge runs `truemargin-evidence-pack` for the month before. It writes every file with a SHA-256 checksum (S3 refuses an Object Lock upload without an MD5 or checksum header) and `manifest.json` last, so a manifest in the bucket means the pack is complete. If the manifest is already there, the run stops. After the controller posts the month's fixes, a run with `"final": true` writes the final pack beside the first under `packs/<month>/final/`; the first is never replaced.
- **The pack is pure Python with a thin Lambda.** `truemargin/evidence/pack.py` builds every byte from its inputs (same inputs, same bytes); the handler only gathers inputs and stores files. It holds: the close checklist and one file per item, the chain check and the anchor, decisions by type, every record of the month, overrides (approvals with edits, rejected agent proposals), the Cedar files by SHA-256, day 29's stop switch history from AppConfig, `config/models.json` and day 27's gate result, day 28's cost per shipment, day 26's payment runs, a README and the manifest (a SHA-256 per file and a hash of the manifest itself).
- **The chain check is day 30's own code, against module 5's exact definition.** `truemargin/evidence/chain.py` re-implements `sha256(prev ascii + "\n" + canonical JSON)` and a Hypothesis test proves it equals module 5's `chain_hash` on arbitrary bodies. It reads the rows directly (`db/evidence_repo.py`), not through module 5's reader. It reports a changed record (`content_changed`), a removed one (`record_missing`), a moved one (`out_of_order`), a column that disagrees with the hashed body (`column_differs`), and a head that no longer matches last month's (`anchor_missing`, `anchor_changed`). Module 5's table and code are unchanged.
- **The month-end close is eight checks in code** (`truemargin/evidence/close.py`), each using the module that owns the rule: goods in transit by Incoterm title date (`incoterms`), accruals including free time the terminal recorded and nobody billed (`freight.bill.FreeTimeRecord`), FX revaluation of open CNY payables (`fx.revaluation`, day 18), the stock book against 1310 and the count (`inventory.reconcile`, day 15), landed cost true-ups and final margins (`margin.true_up`, day 19), approved debit notes against 1320 (day 13), payment runs against the ledger (day 26), and the decision log. Each item names its file in the pack and the test that proves it.
- **What the database cannot give yet is "not checked", never "ok".** Title dates, free time and the margin report are not read from their tables by day 30, so `close_inputs` marks those three items `not checked`, and a month with any item `fix` or `not checked` is not ready.
- **The public copy is planned, not made.** `docs/public-release.md` and `scripts/public_release.py --dry-run` list what to remove, scrub or review. The script has no mode that writes.

## What module 5's hash does not cover

Found by the check, reported in every pack under `notCoveredByHash`, and not fixed here (module 5's code is not day 30's to change):

- The hash covers `prev_hash` and `body` only. The columns `exception_id`, `kind`, `actor`, `actor_kind`, `evidence` and `created_at` are outside it.
- Where the body repeats a column, the check compares them, so a changed `actor` on an approval is caught. Proposals repeat `kind`, `actor`, `evidence`, `exceptionId` and `at`; approvals, edits and rejections repeat `kind`, `decidedBy`, `exceptionId` and `at`; auto-resolutions repeat `exceptionId` and `at`.
- `actor_kind` is in no body, so a proposal re-labelled from `agent` to `person` is not detected. `evidence` is in proposals only. An auto-resolution's `kind`, `actor` and `evidence` are in no body.
- A chain can only prove it is consistent. Deleting the newest records, or rewriting every record with fresh hashes, leaves a consistent chain. The anchor (last month's head, in a bucket nobody can delete from) is what catches both, and only from the second month on.

The fix belongs to module 5: hash a canonical object of the columns plus the body, with a version field so old records verify under the old rule.

**Fixed 18 Dec 2026 (ADR 0031).** The hash now covers `{v: 2, exceptionId, kind, actor, actorKind, evidence, body}`; `created_at` stays out (the body's `at` repeats it and the check compares them). Nothing had been written under the old rule outside tests, so there is no version-1 fallback. `notCoveredByHash` is now empty for every kind.

## Consequences

- COMPLIANCE cannot be undone. A bucket deployed with 2,557 days holds its packs, and costs their storage, for seven years, and CloudFormation cannot delete the stack's bucket while it holds locked objects. `-c evidence_retention_days=1` is there for a trial deploy.
- The monthly Lambda reads the whole decision log each run. At this importer's volume (a few hundred records a month) that is nothing; at a much larger one the check should start from the anchor.
- The pack of the 1st usually says "not ready": the fixes are posted after it. That is the point; the final pack shows what changed.
- The close found a real gap: day 26 releases a supplier bill payment (`Supplier Bill Paid`) and no posting rule books it, so the cash leaves the bank and not the ledger. Since 18 Dec 2026 day 17 posts it (ADR 0031); the close still reports a released payment whose entry is missing.
- [confirm] Nothing here ran on AWS: the Object Lock bucket, the bucket policy denies, the checksum upload, AppConfig's list and get calls, and the schedule are checked against the synthesized template and fakes only.
